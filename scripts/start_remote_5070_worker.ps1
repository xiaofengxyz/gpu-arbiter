# Remote RTX 5070 8GB ComfyUI Worker Launcher (Tailscale Safe Binding)
# Copy this script to your remote RTX 5070 PC (with ComfyUI-aki-v3.2 & Tailscale installed).
# It automatically binds ComfyUI ONLY to the encrypted Tailscale 100.x.y.z IP (never raw public internet).

param(
    [string]$ComfyRoot = "D:\workplace\ComfyUI-aki-v3.2",
    [int]$Port = 8188
)

$ErrorActionPreference = "Stop"
$ComfyPython = Join-Path $ComfyRoot "python\python.exe"
$ComfyMain = Join-Path $ComfyRoot "ComfyUI\main.py"

if (-not (Test-Path $ComfyMain)) {
    Write-Error "ComfyUI main.py not found at $ComfyMain. Pass -ComfyRoot <path>."
    exit 1
}

# Detect Tailscale IPv4 (100.64.0.0/10)
$ListenIp = "127.0.0.1"
$tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
if ($tsCmd) {
    $tsIp = (& tailscale ip -4 2>$null | Select-Object -First 1)
    if ($tsIp -match '^100\.') {
        $ListenIp = $tsIp.Trim()
    }
}

Write-Host "=== Starting Remote RTX 5070 8GB Worker (--lowvram) ===" -ForegroundColor Cyan
Write-Host "Bind Address: http://${ListenIp}:${Port}" -ForegroundColor Yellow
Write-Host "Add this URL in Master Studio -> GPU Cluster Pool!" -ForegroundColor Green

Set-Location (Join-Path $ComfyRoot "ComfyUI")
& $ComfyPython $ComfyMain --lowvram --listen $ListenIp --port $Port
