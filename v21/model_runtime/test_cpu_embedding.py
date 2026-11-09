import pytest
import torch

from cpu_embedding import CPUResidentEmbedding


def test_cpu_lookup_is_exact_and_weights_remain_on_cpu():
    original=torch.nn.Embedding(11,7,dtype=torch.bfloat16)
    weight=original.weight.detach().clone()
    wrapper=CPUResidentEmbedding(original)
    ids=torch.tensor([[0,10,3,3],[1,5,9,0]])
    assert torch.equal(wrapper(ids),torch.nn.functional.embedding(ids,weight))
    assert wrapper.weight.device.type=='cpu' and torch.equal(wrapper.weight,weight)


def test_cuda_lookup_moves_only_result():
    if not torch.cuda.is_available():
        pytest.skip('CUDA device required')
    original=torch.nn.Embedding(11,7,dtype=torch.bfloat16)
    weight=original.weight.detach().clone()
    wrapper=CPUResidentEmbedding(original)
    ids=torch.tensor([[0,10,3,3]],device='cuda')
    actual=wrapper(ids)
    assert actual.device.type=='cuda'
    assert torch.equal(actual.cpu(),torch.nn.functional.embedding(ids.cpu(),weight))
    assert wrapper.weight.device.type=='cpu' and torch.equal(wrapper.weight,weight)
