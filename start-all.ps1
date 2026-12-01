<#
一键启动全部服务：Elasticsearch（记忆库，可选）+ FastAPI 后端(:8000) + Next.js 前端(:3000)
用法:
  .\start-all.ps1            # 启动全部（前端 dev 模式）
  .\start-all.ps1 -Setup     # 首次使用：创建 .venv + 装后端/前端依赖
  .\start-all.ps1 -Prod      # 前端用生产模式（next build && next start）
  .\start-all.ps1 -NoEs      # 跳过 Elasticsearch（长期记忆自动降级 SQLite FTS5）
#>
[CmdletBinding()]
param(
    [switch]$Setup,
    [switch]$Prod,
    [switch]$NoEs
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Logs = Join-Path $Root "logs"
$ApiPort = 8000
$WebPort = 3000
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

# ---------- Python 解释器 ----------
$Py = $null
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (Test-Path $venvPy) {
    $Py = $venvPy
}
elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $Py = "py"
}
elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $Py = "python"
}
if (-not $Py) { throw "未找到 Python（项目要求 >=3.12）。请安装 Python 3.12 后重试。" }
Write-Host "[0/4] Python: $Py"
& $Py -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "Python 版本需 >=3.11（pyproject 要求）。请安装 Python 3.11/3.12 后重试。"
}

# ---------- 首次安装 ----------
if ($Setup) {
    Write-Host "[setup] 重建 .venv 并安装依赖（requirements + uvicorn + 本包可编辑安装）…"
    $venvDir = Join-Path $Root ".venv"
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -3.12 -m venv $venvDir
    }
    else {
        python -m venv $venvDir
    }
    $Py = Join-Path $venvDir "Scripts\python.exe"
    if (-not (Test-Path $Py)) { throw "创建 .venv 失败（需要 Python 3.12）。" }
    & $Py -m pip install --upgrade pip
    & $Py -m pip install -r (Join-Path $Root "requirements.txt") "uvicorn[standard]"
    & $Py -m pip install -e $Root
    if (-not (Test-Path (Join-Path $Root "web\node_modules"))) {
        Write-Host "[setup] 安装前端依赖（npm install）…"
        Push-Location (Join-Path $Root "web")
        try { & npm.cmd install; if ($LASTEXITCODE -ne 0) { throw "npm install 失败" } }
        finally { Pop-Location }
    }
}

# ---------- 依赖自检 ----------
& $Py -c "import uvicorn, fastapi" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "当前 Python 缺少后端依赖（uvicorn / fastapi）。首次使用请运行: .\start-all.ps1 -Setup"
}
if (-not (Test-Path (Join-Path $Root "web\node_modules"))) {
    throw "缺少前端依赖 web\node_modules。首次使用请运行: .\start-all.ps1 -Setup"
}
if (-not (Test-Path (Join-Path $Root ".env"))) {
    Write-Warning "未找到 .env：请复制 .env.example 为 .env 并填入 MINERU_API_KEY / DASHSCOPE_API_KEY"
}

# ---------- 端口预检 ----------
foreach ($p in @($ApiPort, $WebPort)) {
    $busy = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    if ($busy) {
        throw "端口 $p 已被占用（可能是旧实例）。请先停止占用进程再运行本脚本。"
    }
}

# ---------- Elasticsearch（可选，长期记忆后端） ----------
if (-not $NoEs -and (Get-Command docker -ErrorAction SilentlyContinue)) {
    $running = docker ps --format '{{.Names}}'
    $all = docker ps -a --format '{{.Names}}'
    if ($running -match '(?m)^ragcy-es$') {
        Write-Host "[1/4] Elasticsearch: 已在运行（ragcy-es）"
    }
    elseif ($all -match '(?m)^ragcy-es$') {
        Write-Host "[1/4] Elasticsearch: 启动已有容器 ragcy-es"
        docker start ragcy-es | Out-Null
    }
    else {
        Write-Host "[1/4] Elasticsearch: 新建容器 ragcy-es（无 IK 插件；原容器挂载过 E:\elasticsearch-8.15.3\plugins\ik）"
        docker run -d --name ragcy-es -p 9200:9200 `
            -e discovery.type=single-node -e xpack.security.enabled=false `
            -e "ES_JAVA_OPTS=-Xms2g -Xmx2g" `
            docker.elastic.co/elasticsearch/elasticsearch:8.15.3 | Out-Null
    }
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            Invoke-WebRequest -Uri "http://127.0.0.1:9200" -UseBasicParsing -TimeoutSec 2 | Out-Null
            $ready = $true
            break
        }
        catch { Start-Sleep -Seconds 2 }
    }
    if ($ready) { Write-Host "     ES 就绪: http://127.0.0.1:9200" }
    else { Write-Warning "ES 60 秒内未就绪，长期记忆将自动降级 SQLite FTS5（不影响启动）" }
}
else {
    Write-Host "[1/4] Elasticsearch: 跳过（-NoEs 或 Docker 不可用；长期记忆自动降级 SQLite FTS5）"
}

# ---------- 启动后端 / 前端 ----------
$env:PYTHONPATH = Join-Path $Root "backend"
$apiLog = Join-Path $Logs "api.log"
$apiErr = Join-Path $Logs "api.err.log"
$webLog = Join-Path $Logs "web.log"
$webErr = Join-Path $Logs "web.err.log"
$procs = @()

Write-Host "[2/4] FastAPI 后端:  http://127.0.0.1:$ApiPort  （日志 logs\api.log）"
$api = Start-Process -FilePath $Py `
    -ArgumentList @("-m", "uvicorn", "app.main:app", "--reload", "--port", "$ApiPort") `
    -WorkingDirectory $Root `
    -RedirectStandardOutput $apiLog -RedirectStandardError $apiErr `
    -PassThru -WindowStyle Hidden
$procs += $api

$webDir = Join-Path $Root "web"
if ($Prod) {
    Write-Host "[3/4] Next.js 前端（生产模式）: http://127.0.0.1:$WebPort"
    Push-Location $webDir
    try {
        & npm.cmd run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build 失败，见 $webLog" }
    }
    finally { Pop-Location }
    $web = Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "start") `
        -WorkingDirectory $webDir `
        -RedirectStandardOutput $webLog -RedirectStandardError $webErr `
        -PassThru -WindowStyle Hidden
}
else {
    Write-Host "[3/4] Next.js 前端（dev）: http://127.0.0.1:$WebPort"
    $web = Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "dev") `
        -WorkingDirectory $webDir `
        -RedirectStandardOutput $webLog -RedirectStandardError $webErr `
        -PassThru -WindowStyle Hidden
}
$procs += $web

Write-Host ""
Write-Host "[4/4] 全部服务启动中。访问 http://127.0.0.1:$WebPort"
Write-Host "      查看日志: logs\api.log / logs\web.log"
Write-Host "      按 Ctrl+C 停止全部服务"
try {
    Get-Content -Path $apiLog, $webLog -Wait -ErrorAction SilentlyContinue
}
finally {
    Write-Host ""
    Write-Host "[stop] 停止后端(:$ApiPort) / 前端(:$WebPort)…"
    foreach ($p in $procs) {
        if ($p -and -not $p.HasExited) {
            & taskkill /PID $p.Id /T /F 2>$null | Out-Null
        }
    }
}
