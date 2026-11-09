param(
    [Parameter(Mandatory=$true)][string]$PythonPath,
    [Parameter(Mandatory=$true)][string]$StateDirectory,
    [Parameter(Mandatory=$true)][string]$DataDirectory,
    [Parameter(Mandatory=$true)][string]$ModelEnvFile,
    [string]$SourceRoot=$PSScriptRoot,
    [string]$Project='sqlbot-clean-local',
    [int]$Port=18810,
    [int]$McpPort=18811,
    [switch]$FetchData
)
$ErrorActionPreference='Stop'
$taskPython=(Resolve-Path -LiteralPath $PythonPath).Path
$taskSource=(Resolve-Path -LiteralPath $SourceRoot).Path
$taskModelEnv=(Resolve-Path -LiteralPath $ModelEnvFile).Path
$taskScript=Join-Path $taskSource 'SQLBot\tools\local_deploy\deploy.py'
if(-not (Test-Path -LiteralPath (Join-Path $taskSource 'release-manifest.json'))){throw 'A fixed source release with a manifest is required.'}
if($FetchData){
    & $taskPython $taskScript fetch-data --state-dir $StateDirectory --source-root $taskSource --data-dir $DataDirectory
    if($LASTEXITCODE -ne 0){throw 'Public data verification/download failed; preserve existing files.'}
}
& $taskPython $taskScript up --state-dir $StateDirectory --project $Project --source-root $taskSource --data-dir $DataDirectory --model-env $taskModelEnv --port $Port --mcp-port $McpPort
if($LASTEXITCODE -ne 0){throw 'Clean deployment stopped with evidence retained. Re-run the same command after investigating; do not delete volumes.'}
Write-Output "Clean deployment ready at http://127.0.0.1:$Port . Private credentials and ownership state remain in the specified state directory."
