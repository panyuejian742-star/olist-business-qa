"""Local validation adapter. Runs real frozen Qwen weights, not canned answers."""
import sys,os
from pathlib import Path
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,os.environ.get('SQLBOT_RUNTIME_VENDOR',str(ROOT/'vendor')))
os.environ['HF_HUB_OFFLINE']='1'
os.environ['TRANSFORMERS_OFFLINE']='1'
os.environ['HF_HOME']=str(ROOT/'cache')
import asyncio,json,time,threading,uuid,secrets,hashlib,queue
from contextlib import asynccontextmanager
import torch
from transformers import AutoTokenizer,AutoModelForCausalLM,BitsAndBytesConfig,TextIteratorStreamer,StoppingCriteria
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import StreamingResponse
import uvicorn
from starlette.concurrency import run_in_threadpool
from inference_gate import GenerationGate,QueueFull,QueueWaitTimeout,ClientGone

MODEL_ID='Qwen2.5-7B-Instruct-local-nf4'
MODEL_PATH=os.environ.get('SQLBOT_MODEL_PATH',str(Path.home() / 'models' / 'Qwen2.5-7B-Instruct-ms'))
OUT=Path(os.environ.get('SQLBOT_VALIDATION_OUT', str(Path.home() / '.olist-business-qa' / 'model')))
config=dict(l.split('=',1) for l in Path(os.environ.get('SQLBOT_VALIDATION_ENV',ROOT.parent/'validation.env')).read_text().splitlines() if '=' in l)
API_KEY=config['MODEL_API_KEY']
gate=GenerationGate(max_pending=4,wait_seconds=90)
trace_lock=threading.Lock()
tokenizer=None
model=None
PROFILE=os.environ.get('SQLBOT_INFERENCE_PROFILE','legacy')
if PROFILE not in ('legacy','gpu-head','resident-embedding'):raise ValueError('Unknown inference profile')
PREFILL_CHUNK=int(os.environ.get('SQLBOT_PREFILL_CHUNK','128' if PROFILE=='legacy' else '512'))
if not 32<=PREFILL_CHUNK<=1024:raise ValueError('Prefill chunk must be 32..1024')
# Original 8k acceptance runs remain the default. A domain using the native
# upstream RAG prompt may opt into a larger bounded context, measured separately.
MAX_INPUT_TOKENS=int(os.environ.get('SQLBOT_MAX_INPUT_TOKENS','8192'))
if not 512<=MAX_INPUT_TOKENS<=32768:raise ValueError('Input limit must be 512..32768 for these fixed weights')

@asynccontextmanager
async def lifespan(app):
 global tokenizer,model
 torch.set_num_threads(4)
 tokenizer=AutoTokenizer.from_pretrained(MODEL_PATH,local_files_only=True,trust_remote_code=False)
 q=BitsAndBytesConfig(load_in_4bit=True,bnb_4bit_quant_type='nf4',bnb_4bit_use_double_quant=True,bnb_4bit_compute_dtype=torch.bfloat16,llm_int8_enable_fp32_cpu_offload=True)
 placement={'model.embed_tokens':'cpu','model.layers':0,'model.norm':0,'lm_head':'cpu' if PROFILE=='legacy' else 0}
 model=AutoModelForCausalLM.from_pretrained(MODEL_PATH,local_files_only=True,trust_remote_code=False,quantization_config=q,device_map=placement,dtype=torch.bfloat16,attn_implementation='sdpa').eval()
 embedding_info={}
 if PROFILE=='resident-embedding':
  from accelerate.hooks import remove_hook_from_module
  from cpu_embedding import CPUResidentEmbedding
  embedding=model.get_input_embeddings()
  hook=getattr(embedding,'_hf_hook',None)
  embedding_info={'previous_hook':type(hook).__name__,'previous_offload':getattr(hook,'offload',None)}
  if hook is None or not getattr(hook,'offload',False):raise RuntimeError('Expected embedding offload hook')
  # detach_hook materializes the exact frozen CPU weight from weights_map.
  remove_hook_from_module(embedding)
  if embedding.weight.device.type=='meta':raise RuntimeError('Embedding weight was not restored')
  model.set_input_embeddings(CPUResidentEmbedding(embedding))
  embedding_info.update(weight_device=str(embedding.weight.device),weight_dtype=str(embedding.weight.dtype),weight_bytes=embedding.weight.numel()*embedding.weight.element_size(),head_device=str(model.lm_head.weight.device),head_dtype=str(model.lm_head.weight.dtype))
  torch.cuda.empty_cache()
 OUT.mkdir(parents=True,exist_ok=True)
 (OUT/'model_runtime.json').write_text(json.dumps({'model':MODEL_ID,'path':MODEL_PATH,'torch':torch.__version__,'quantization':'bitsandbytes 0.50.2 NF4 double quant','device_map':getattr(model,'hf_device_map',{'':str(model.device)}),'memory_bytes':model.get_memory_footprint(),'max_input_tokens':MAX_INPUT_TOKENS,'max_new_tokens':1536,'prefill_chunk_tokens':PREFILL_CHUNK,'profile':PROFILE,'embedding_implementation':embedding_info},ensure_ascii=False,indent=2),encoding='utf-8')
 (OUT/'loaded_source_sha256.json').write_text(json.dumps({p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in [Path(__file__),ROOT/'cpu_embedding.py',ROOT/'inference_gate.py']},indent=2),encoding='utf-8')
 (OUT/'admission_policy.json').write_text(json.dumps({'max_active':1,'max_pending':gate.max_pending,'wait_seconds':gate.wait_seconds,'order':'FIFO','cancellation':'cooperative; slot held until worker actually finishes'},indent=2),encoding='utf-8')
 print('MODEL_READY',flush=True)
 yield

app=FastAPI(lifespan=lifespan)
def authorize(request):
 if not secrets.compare_digest(request.headers.get('authorization',''),'Bearer '+API_KEY): raise HTTPException(401,'Invalid validation API key')

@app.get('/v1/models')
def models(request:Request):
 authorize(request)
 return {'object':'list','data':[{'id':MODEL_ID,'object':'model','owned_by':'local-validation'}],'local_admission':gate.snapshot()}

def save_trace(record):
 with trace_lock:
  with (OUT/'model_requests.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(record,ensure_ascii=False)+'\n')

def admission_event(rid,event,**extra):
 with trace_lock:
  with (OUT/'admission_events.jsonl').open('a',encoding='utf-8') as f:
   f.write(json.dumps({'id':rid,'event':event,'unix':time.time(),**gate.snapshot(),**extra})+'\n')

class CancelledGeneration(StoppingCriteria):
 def __init__(self,event):self.event=event
 def __call__(self,input_ids,scores,**kwargs):return self.event.is_set()

@app.post('/v1/chat/completions')
async def completions(request:Request,body:dict):
 authorize(request)
 messages=body.get('messages',[])
 if not isinstance(messages,list) or not messages or any(not isinstance(m,dict) for m in messages):raise HTTPException(400,'messages must be a nonempty object list')
 raw_max=body.get('max_tokens',body.get('max_completion_tokens',1536))
 if raw_max is None:raw_max=1536
 if type(raw_max) is not int or raw_max<1:raise HTTPException(400,'max_tokens must be a positive integer')
 max_tokens=min(raw_max,1536)
 normalized=[]
 for msg in messages:
  content=msg.get('content','')
  if isinstance(content,list):content='\n'.join(p.get('text','') for p in content if isinstance(p,dict))
  normalized.append({'role':'system' if msg.get('role')=='developer' else msg.get('role','user'),'content':content})
  if not isinstance(content,str):raise HTTPException(400,'message content must be text')
 def tokenize():
  text=tokenizer.apply_chat_template(normalized,tokenize=False,add_generation_prompt=True)
  return tokenizer(text,return_tensors='pt')
 inputs=await run_in_threadpool(tokenize)
 prompt_tokens=inputs['input_ids'].shape[1]
 if prompt_tokens>MAX_INPUT_TOKENS:raise HTTPException(400,f'Validation input limit exceeded: {prompt_tokens}>{MAX_INPUT_TOKENS} tokens')
 rid='chatcmpl-'+uuid.uuid4().hex;arrived=time.monotonic()
 admission_event(rid,'arrived')
 try:ticket,wait_s=await gate.acquire(request.is_disconnected)
 except QueueFull:
  admission_event(rid,'queue_full');raise HTTPException(503,'Local model queue is full; retry later',headers={'Retry-After':'1'})
 except QueueWaitTimeout:
  admission_event(rid,'queue_timeout',queue_wait_s=time.monotonic()-arrived);raise HTTPException(503,'Local model queue wait timed out; retry later',headers={'Retry-After':'1'})
 except ClientGone:
  admission_event(rid,'disconnected_while_queued');raise HTTPException(499,'Client disconnected while queued')
 except asyncio.CancelledError:
  admission_event(rid,'cancelled_while_queued');raise
 try:admission_event(rid,'started',queue_wait_s=wait_s)
 except BaseException:
  gate.release(ticket);raise
 # Accelerate uses meta placeholders for offloaded embedding parameters;
 # model.device is therefore not a valid destination for input tensors.
 started=time.monotonic();created=int(time.time());stop=threading.Event();done=threading.Event()
 timings={};outcome={};errors=[]
 class BufferedStreamer(TextIteratorStreamer):
  def on_finalized_text(self,text,stream_end=False):
   # Public streamer callback; an async HTTP consumer polls this owned queue
   # without blocking the event loop or monopolizing a thread-pool worker.
   if text:chunks.put(text)
 chunks=queue.Queue()
 def infer(kwargs):
  nonlocal inputs
  inputs={k:v.to('cuda:0') for k,v in inputs.items()}
  with torch.inference_mode():
   torch.cuda.reset_peak_memory_stats()
   past=None
   # Exact incremental prefill of the unchanged prompt, bounded attention memory.
   if prompt_tokens>512:
    for start in range(0,prompt_tokens-1,PREFILL_CHUNK):
     if stop.is_set():return None
     end=min(start+PREFILL_CHUNK,prompt_tokens-1)
     result=model(input_ids=inputs['input_ids'][:,start:end],attention_mask=inputs['attention_mask'][:,:end],past_key_values=past,use_cache=True,logits_to_keep=1)
     past=result.past_key_values
     if (start//PREFILL_CHUNK)%8==0:print('PREFILL',end,'/',prompt_tokens,'elapsed',round(time.monotonic()-started,1),flush=True)
    del result
   extra={'past_key_values':past} if past is not None else {}
   torch.cuda.synchronize()
   timings['prefill_s']=time.monotonic()-started
   print('GENERATE',rid,'prompt',prompt_tokens,'elapsed',round(time.monotonic()-started,1),flush=True)
   result=model.generate(**inputs,max_new_tokens=max_tokens,do_sample=False,pad_token_id=tokenizer.eos_token_id,logits_to_keep=1,stopping_criteria=[CancelledGeneration(stop)],**extra,**kwargs)
   torch.cuda.synchronize()
   timings.update(generation_s=time.monotonic()-started-timings['prefill_s'],completion_tokens_actual=result.shape[1]-prompt_tokens,cuda_peak_allocated_bytes=torch.cuda.max_memory_allocated(),cuda_peak_reserved_bytes=torch.cuda.max_memory_reserved())
   print('GENERATED',rid,'elapsed',round(time.monotonic()-started,1),flush=True)
   return result
 def worker():
  try:
   kwargs={'streamer':BufferedStreamer(tokenizer,skip_prompt=True,skip_special_tokens=True)} if body.get('stream') else {}
   result=infer(kwargs)
   n=0 if result is None else result.shape[1]-prompt_tokens
   answer='' if result is None else tokenizer.decode(result[0,prompt_tokens:],skip_special_tokens=True)
   outcome.update(answer=answer,tokens=n)
  except Exception as e:
   import traceback
   traceback.print_exc()
   errors.append(type(e).__name__)
  finally:
   try:
    save_trace({'id':rid,'messages':normalized,'answer':outcome.get('answer',''),'prompt_tokens':prompt_tokens,'completion_tokens':outcome.get('tokens',0),'elapsed_s':time.monotonic()-started,'queue_wait_s':wait_s,'cancelled':stop.is_set(),'errors':errors,'timings':timings,'profile':PROFILE})
   except Exception:
    errors.append('TraceWriteError')
   try:admission_event(rid,'finished',cancelled=stop.is_set(),error=bool(errors))
   except Exception:errors.append('AdmissionWriteError')
   finally:
    # HTTP cancellation cannot release GPU ownership early. This finally also
    # covers CUDA transfer, streamer construction and inference exceptions.
    gate.release(ticket);done.set()
 try:
  thread=threading.Thread(target=worker,daemon=True);thread.start()
 except BaseException:
  gate.release(ticket);raise
 if not body.get('stream'):
  try:
   while not done.is_set():
    if await request.is_disconnected():raise HTTPException(499,'Client disconnected during inference')
    await asyncio.sleep(.025)
   if errors:raise HTTPException(500,'Local inference failed: '+errors[0])
   n=outcome['tokens'];answer=outcome['answer']
   return {'id':rid,'object':'chat.completion','created':created,'model':MODEL_ID,'choices':[{'index':0,'message':{'role':'assistant','content':answer},'finish_reason':'length' if n>=max_tokens else 'stop'}],'usage':{'prompt_tokens':prompt_tokens,'completion_tokens':n,'total_tokens':prompt_tokens+n}}
  finally:
   if not done.is_set():stop.set()
 def event(delta,finish=None,usage=None):
  obj={'id':rid,'object':'chat.completion.chunk','created':created,'model':MODEL_ID,'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
  if usage is not None:obj['choices']=[];obj['usage']=usage
  return 'data: '+json.dumps(obj,ensure_ascii=False)+'\n\n'
 async def generate():
  try:
   yield event({'role':'assistant','content':''})
   while not done.is_set() or not chunks.empty():
    try:piece=chunks.get_nowait()
    except queue.Empty:await asyncio.sleep(.025);continue
    yield event({'content':piece})
   if errors:
    yield 'data: '+json.dumps({'error':{'message':errors[0],'type':'local_inference_error'}})+'\n\n'
    yield 'data: [DONE]\n\n';return
   n=outcome['tokens']
   yield event({},'length' if n>=max_tokens else 'stop')
   if body.get('stream_options',{}).get('include_usage'):yield event({},usage={'prompt_tokens':prompt_tokens,'completion_tokens':n,'total_tokens':prompt_tokens+n})
   yield 'data: [DONE]\n\n'
  finally:
   if not done.is_set():stop.set()
 return StreamingResponse(generate(),media_type='text/event-stream')

if __name__=='__main__':
 (ROOT/'server.pid').write_text(str(os.getpid()))
 uvicorn.run(app,host='0.0.0.0',port=18802,log_level='warning')
