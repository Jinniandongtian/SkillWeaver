param(
    [ValidateSet('Start', 'Status', 'Stop')][string]$Action = 'Status',
    [int]$Port = 18087,
    [int]$ContextSize = 16384,
    [int]$GpuLayers = 28,
    [ValidateRange(1, 16384)][int]$MaxOutputTokens = 1024
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$root = Join-Path $env:USERPROFILE 'SkillWeaver-Qwen7B'
$model = Join-Path $root 'models\qwen2.5-coder-7b-instruct-q4_k_m.gguf'
$template = Join-Path $root 'qwen25_coder_tools.jinja'
$exe = Get-ChildItem (Join-Path $root 'bin-tools-b6500') -Filter 'llama-server.exe' -Recurse |
    Select-Object -First 1
$listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
    Select-Object -First 1

function Get-Health {
    try { Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 3 }
    catch { @{status = 'not_ready'; message = $_.Exception.Message} }
}

if ($Action -eq 'Status') {
    @{root = $root; port = $Port; listener = $listener.OwningProcess; health = (Get-Health)} |
        ConvertTo-Json -Depth 4
    exit 0
}

if ($listener) {
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)"
    if (-not $exe -or $owner.ExecutablePath -ne $exe.FullName) {
        throw "Port $Port belongs to another process; leaving it untouched."
    }
    if ($Action -eq 'Stop') {
        Stop-Process -Id $listener.OwningProcess
        Write-Output "Stopped Qwen server PID $($listener.OwningProcess)"
        exit 0
    }
    Get-Health | ConvertTo-Json
    exit 0
}
if ($Action -eq 'Stop') { Write-Output 'Qwen server is not running'; exit 0 }
if (-not $exe) { throw 'llama-server.exe has not been installed in the deployment bin directory.' }
if (-not (Test-Path $template)) { throw 'The official tool template is missing; run start --sync-script.' }
if (-not (Test-Path $model) -or (Get-Item $model).Length -ne 4683073536) {
    throw 'The official Q4_K_M model download is incomplete.'
}

$serverArgs = @(
    '--model', ('"' + $model + '"'),
    '--alias', 'Qwen/Qwen2.5-Coder-7B-Instruct',
    '--jinja', '--n-predict', $MaxOutputTokens,
    '--chat-template-file', ('"' + $template + '"'),
    '--host', '127.0.0.1', '--port', $Port,
    '--ctx-size', $ContextSize, '--parallel', 1, '--no-context-shift',
    '--n-gpu-layers', $GpuLayers,
    '--threads', 8, '--batch-size', 256, '--ubatch-size', 128,
    '--flash-attn', 'on', '--cache-type-k', 'q8_0', '--cache-type-v', 'q8_0'
)
$stdout = Join-Path $root 'logs\server.stdout.log'
$stderr = Join-Path $root 'logs\server.stderr.log'
# Preserve diagnostics across restarts instead of truncating the previous run.
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
foreach ($log in @($stdout, $stderr)) {
    if (Test-Path $log) { Copy-Item $log ($log + '.' + $stamp + '.bak') }
}
# WMI starts the process outside the SSH session's process tree, so it survives logout.
$commandLine = 'cmd.exe /d /s /c ""' + $exe.FullName + '" ' +
    ($serverArgs -join ' ') + ' 1>"' + $stdout + '" 2>"' + $stderr + '""'
$created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $commandLine
    CurrentDirectory = $exe.DirectoryName
}
if ($created.ReturnValue -ne 0) { throw "Failed to launch server: WMI return code $($created.ReturnValue)" }
@{launcher_pid = $created.ProcessId; port = $Port; context_size = $ContextSize; gpu_layers = $GpuLayers;
  max_output_tokens = $MaxOutputTokens; chat_template = $template;
  runtime_version = 'b6500';
  runtime_archive_sha256 = '332db710437eda65f4b98e487126be314e9ecbe7ec1ec8394feb6f5af34a16bb';
  chat_template_sha256 = (Get-FileHash $template -Algorithm SHA256).Hash;
  quantization = 'Q4_K_M'; model_sha256 = '509287f78cb4d4cf6b3843734733b914b2c158e43e22a7f4bf5e963800894d3c';
  command = $commandLine} | ConvertTo-Json -Depth 3 |
    Set-Content (Join-Path $root 'deployment.json') -Encoding UTF8
Write-Output "Started Qwen launcher PID $($created.ProcessId); inspect logs and /health for readiness."
