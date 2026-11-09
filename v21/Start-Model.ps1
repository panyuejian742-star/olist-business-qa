param(
    [Parameter(Mandatory=$true)][string]$PythonPath,
    [Parameter(Mandatory=$true)][string]$ModelPath,
    [Parameter(Mandatory=$true)][string]$EnvFile,
    [Parameter(Mandatory=$true)][string]$RuntimeVendorPath,
    [string]$Root=$PSScriptRoot,
    [string]$OutputDirectory
)
$ErrorActionPreference='Stop'
$taskRoot=(Resolve-Path -LiteralPath $Root).Path
$taskPython=(Resolve-Path -LiteralPath $PythonPath).Path
$taskModel=(Resolve-Path -LiteralPath $ModelPath).Path
$taskEnv=(Resolve-Path -LiteralPath $EnvFile).Path
$taskVendor=(Resolve-Path -LiteralPath $RuntimeVendorPath).Path
if (Get-NetTCPConnection -LocalPort 18802 -State Listen -ErrorAction SilentlyContinue) { throw 'Port 18802 is occupied. Reuse the verified running service or stop only its verified owned process before recovery.' }
if (-not (Test-Path -LiteralPath (Join-Path $taskModel 'config.json'))) { throw 'Model config.json missing; no model download is performed.' }
if (-not $OutputDirectory) { $OutputDirectory=Join-Path $taskRoot '.runtime\model' }
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$taskOutput=(Resolve-Path -LiteralPath $OutputDirectory).Path
$env:SQLBOT_VALIDATION_ENV=$taskEnv
$env:SQLBOT_MODEL_PATH=$taskModel
$env:SQLBOT_RUNTIME_VENDOR=$taskVendor
$env:SQLBOT_VALIDATION_OUT=$taskOutput
$env:SQLBOT_INFERENCE_PROFILE='resident-embedding'
$env:SQLBOT_PREFILL_CHUNK='512'
$env:SQLBOT_MAX_INPUT_TOKENS='12288'
$taskScript=Join-Path $taskRoot 'model_runtime\serve_model.py'
$taskProcess=Start-Process -FilePath $taskPython -ArgumentList @('-u',('"'+$taskScript+'"')) -WorkingDirectory $taskRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $taskOutput 'server.stdout.log') -RedirectStandardError (Join-Path $taskOutput 'server.stderr.log') -PassThru
@{parent_pid=$taskProcess.Id;script=$taskScript;python=$taskPython;model=$taskModel;output=$taskOutput;env_file=$taskEnv;runtime_vendor=$taskVendor} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $taskOutput 'launch.json') -Encoding utf8
Write-Output "Started owned model parent PID $($taskProcess.Id). Wait for MODEL_READY in $taskOutput\server.stdout.log."
