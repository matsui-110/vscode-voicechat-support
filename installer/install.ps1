# vscode-voice-chat のインストーラー。install.cmd から呼ばれる(PowerShell 5.1 で動く)。
# 管理者権限は不要。再実行すると、済んだ段階は飛ばして続きから進む。
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'vscode-voice-chat'),
    [switch]$NoTts,
    # 試験用: ユーザー設定の場所を差し替える
    [string]$SettingsPath = (Join-Path $env:USERPROFILE '.claude\settings.json'),
    [string]$KeybindingsPath = (Join-Path $env:APPDATA 'Code\User\keybindings.json'),
    [string]$CopilotHooksPath = (Join-Path $env:USERPROFILE '.copilot\hooks\vscode-voice-chat.json'),
    # 試験用: 旧名(vscalude-voice)で入れた既定の導入先の場所を差し替える。ここにあり、目印が確かめられたものだけ、移行後に消す
    [string]$LegacyDefaultDir = (Join-Path $env:LOCALAPPDATA 'vscalude-voice'),
    # 試験用: 設定画面のショートカットを作る場所(スタートメニューの「プログラム」)を差し替える
    [string]$StartMenuDir = [Environment]::GetFolderPath('Programs')
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

# ---- 固定する版と、直接ダウンロードするものの SHA256 ----
$UvVersion = '0.13.17'
$UvUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip"
$UvSha = '36f0b1614657755db8782842a627bc56f293a6275cfc5d14fa2d62b215646a55'     # 公式の .sha256 と一致
$MinGitUrl = 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip'
$MinGitSha = 'e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28'  # リリースページの値と一致
$ModelUrl = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8.tar.bz2'
$ModelSha = '4b0a800ef29f4f4c8667339bf6f60d5bfdc2852ddc9dc5741aea65b6f8d1306b'
$ModelDir = 'sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8'
$TtsRepo = 'https://github.com/Aratako/Irodori-TTS-Server'
$TtsCommit = '274f55f8db3b127b902387a76999efd7006f9f0d'
$PythonSpec = '3.12'
# 段階ごとの空き容量の目安(GB)。導入後の大きさの実測(読み上げあり 7.9GB、なし 約1.0GB)に、ダウンロード分と余裕を足した。
# 済んだ段階は数えない(更新や続きからの再開で、空きが少ない PC を止めないため)
$StageGb = [ordered]@{ uv = 0.3; python = 0.2; venv = 0.6; parakeet = 1.5; mingit = 0.3; 'tts-src' = 0.2; 'tts-venv' = 6.5; 'tts-models' = 2.2 }
$FinishGb = 0.1   # 何も残っていないときの値(設定の書き換えなど)

$SetupDir = $PSScriptRoot
$Payload = Join-Path (Split-Path $SetupDir -Parent) 'payload'
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$ProductName = 'vscode-voice-chat'
$LegacyName = 'vscalude-voice'   # 旧名。旧版からの移行のためだけに残す
$Marker = Join-Path $InstallDir ".$ProductName-install.json"
$LegacyMarker = Join-Path $InstallDir ".$LegacyName-install.json"
$LegacyCopilotHooksPath = Join-Path (Split-Path $CopilotHooksPath -Parent) "$LegacyName.json"
$StateDir = Join-Path $InstallDir '.install'
$Downloads = Join-Path $StateDir 'downloads'
$Total = 8
$Stage = '準備'
$Clock = [Diagnostics.Stopwatch]::StartNew()

function Say([string]$m, [string]$color = '') {
    if ($color) { Write-Host $m -ForegroundColor $color } else { Write-Host $m }
}
function Step([int]$n, [string]$name) {
    $script:Stage = $name
    Say ''
    Say ("[{0}/{1}] {2}  (経過 {3:mm\:ss})" -f $n, $Total, $name, $Clock.Elapsed) Cyan
}
function Fail([string]$m) { throw $m }

function Test-Done([string]$name, [string]$key) {
    $f = Join-Path $StateDir "$name.done"
    (Test-Path -LiteralPath $f) -and ((Get-Content -LiteralPath $f -Raw).Trim() -eq $key)
}
function Set-Done([string]$name, [string]$key) {
    New-Item -ItemType Directory -Force $StateDir | Out-Null
    [IO.File]::WriteAllText((Join-Path $StateDir "$name.done"), $key)
}

# 外部コマンドを実行し、0以外で終わったら失敗にする(出力はそのまま画面へ)
function Run([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { Fail "$([IO.Path]::GetFileName($exe)) が失敗しました(終了コード $LASTEXITCODE): $($arguments -join ' ')" }
}

# まだ済んでいない段階の分だけを足した、必要な空き容量(GB)。段階の「済み」の判定は、各段階と同じにしてある
function Get-NeedGb([bool]$tts) {
    $done = @{
        'uv'         = (Test-Done 'uv' $UvVersion) -and (Test-Path (Join-Path $InstallDir 'tools\uv\uv.exe'))
        'python'     = (Test-Done 'python' $PythonSpec)
        'venv'       = (Test-Done 'venv' (Get-Sha (Join-Path $SetupDir 'requirements.txt'))) -and (Test-Path (Join-Path $InstallDir '.venv\Scripts\python.exe'))
        'parakeet'   = (Test-Done 'parakeet' $ModelSha) -and (Test-Path (Join-Path $InstallDir 'voice\models\parakeet-ja\model.int8.onnx'))
        'mingit'     = [bool](Get-Command git.exe -ErrorAction SilentlyContinue) -or ((Test-Done 'mingit' $MinGitSha) -and (Test-Path (Join-Path $InstallDir 'tools\mingit\cmd\git.exe')))
        'tts-src'    = (Test-Done 'tts-src' $TtsCommit)
        'tts-venv'   = (Test-Done 'tts-venv' "$TtsCommit-cu128-$PythonSpec") -and (Test-Path (Join-Path $InstallDir 'tts-server\server\.venv\Scripts\python.exe'))
        'tts-models' = (Test-Done 'tts-models' (Get-Sha (Join-Path $SetupDir 'hf_fetch.py')))
    }
    $need = 0.0
    foreach ($k in $StageGb.Keys) {
        if ($k -like 'tts-*' -or $k -eq 'mingit') { if (-not $tts) { continue } }
        if (-not $done[$k]) { $need += $StageGb[$k] }
    }
    if ($need -le 0) { return $FinishGb }
    return $need
}

function Get-Sha([string]$f) { (Get-FileHash -Algorithm SHA256 -LiteralPath $f).Hash.ToLower() }

# ダウンロードして SHA256 を照合する。済んでいれば飛ばす。途中までなら curl の続き取得を使う
function Get-Verified([string]$url, [string]$dest, [string]$sha) {
    if ((Test-Path -LiteralPath $dest) -and (Get-Sha $dest) -eq $sha) { Say "  ダウンロード済み: $(Split-Path $dest -Leaf)"; return }
    New-Item -ItemType Directory -Force (Split-Path $dest -Parent) | Out-Null
    $part = "$dest.part"
    Say "  ダウンロード: $url"
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    $ok = $false
    for ($i = 1; $i -le 3 -and -not $ok; $i++) {
        if (Test-Path -LiteralPath $curl) {
            & $curl -L --fail --progress-bar --show-error -C - -o $part $url
            $ok = ($LASTEXITCODE -eq 0)
        } else {
            try { (New-Object Net.WebClient).DownloadFile($url, $part); $ok = $true } catch { $ok = $false }
        }
        if (-not $ok) { Say "  失敗しました。やり直します($i/3)" Yellow; Start-Sleep 3 }
    }
    if (-not $ok) { Fail "ダウンロードできません。ネットワークを確認してください: $url" }
    $got = Get-Sha $part
    if ($got -ne $sha) {
        Remove-Item -LiteralPath $part -Force
        Fail "ダウンロードしたファイルの SHA256 が一致しません(期待 $sha、実際 $got)。もう一度実行してください: $url"
    }
    Move-Item -LiteralPath $part -Destination $dest -Force
}

# 深いパスも消せるよう、cmd の rd に \\?\ を付けて渡す
function Remove-Tree([string]$p) {
    if (Test-Path -LiteralPath $p) {
        & cmd.exe /c rd /s /q ('"\\?\' + $p + '"')
        if (Test-Path -LiteralPath $p) { Say "  削除できませんでした(残しておきます): $p" Yellow }
    }
}

function Get-Gpu {
    $smi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    $path = if ($smi) { $smi.Source } else { $null }
    if (-not $path) {
        foreach ($c in @("$env:SystemRoot\System32\nvidia-smi.exe", "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe")) {
            if (Test-Path $c) { $path = $c; break }
        }
    }
    if (-not $path) { return $null }
    $best = $null
    foreach ($line in @(& $path --query-gpu=name,memory.total,driver_version --format=csv,noheader,nounits)) {
        $p = $line -split ',\s*'
        if ($p.Count -ge 3 -and $p[1] -match '^\d+$') {
            $g = [pscustomobject]@{ Name = $p[0]; MemMiB = [int]$p[1]; Driver = $p[2]; Cap = $null }
            if (-not $best -or $g.MemMiB -gt $best.MemMiB) { $best = $g }
        }
    }
    if ($best) {
        $cap = @(& $path --query-gpu=compute_cap --format=csv,noheader) | Select-Object -First 1
        if ($cap -match '^\d+\.\d+$') { $best.Cap = [double]$cap }
    }
    return $best
}

function Stop-Manager([string]$dir = $InstallDir) {
    $pidFile = Join-Path $dir 'voice\.manager.pid'
    $py = Join-Path $dir '.venv\Scripts\python.exe'
    # その導入先に管理プロセスの記録があるときだけ止める(止める対象は、その記録の PID だけ)
    if ((Test-Path $pidFile) -and (Test-Path $py)) {
        Say "  動作中の音声チャットを止めます: $dir"
        & $py (Join-Path $dir 'voice\start.py') --stop
    }
}

# 旧名(vscalude-voice)の既定の導入先。目印の名前と場所が一致するときだけ返す(違えば $null)
function Find-LegacyDir {
    $d = [IO.Path]::GetFullPath($LegacyDefaultDir).TrimEnd('\')
    if ($d -eq $InstallDir.TrimEnd('\')) { return $null }   # 同じ場所なら、その場の更新として扱う
    $m = Join-Path $d ".$LegacyName-install.json"
    if (-not (Test-Path -LiteralPath $m)) { return $null }
    try { $info = Get-Content -LiteralPath $m -Raw | ConvertFrom-Json } catch { return $null }
    if ($info.name -eq $LegacyName -and ([IO.Path]::GetFullPath($info.installDir).TrimEnd('\') -eq $d)) { return $d }
    return $null
}

# 旧版の導入先から、利用者の設定を新しい導入先へ写す(新しい導入先にすでにあるものは上書きしない)
function Import-Legacy([string]$old) {
    Say "  旧版($old)から設定を引き継ぎます"
    foreach ($rel in 'voice\config.json', 'voice\readings.json') {
        $src = Join-Path $old $rel
        if (Test-Path -LiteralPath $src) {
            $dst = Join-Path $InstallDir $rel
            New-Item -ItemType Directory -Force (Split-Path $dst -Parent) | Out-Null
            if (Copy-IfMissing $src $dst) { Say "    引き継ぎました: $rel" }
        }
    }
    $vsrc = Join-Path $old 'tts-server\voices'
    if (Test-Path -LiteralPath $vsrc) {
        $vdst = Join-Path $InstallDir 'tts-server\voices'
        New-Item -ItemType Directory -Force $vdst | Out-Null
        foreach ($f in Get-ChildItem -LiteralPath $vsrc -File) {
            if ($f.Name -match '^claude_[0-2]\.wav$' -or $f.Name -eq 'voices.json') { continue }   # 同梱の声は新しい版のものを使う
            if (Copy-IfMissing $f.FullName (Join-Path $vdst $f.Name)) { Say "    引き継ぎました: 声 $($f.Name)" }
        }
        Warn-VoiceAliases (Join-Path $vsrc 'voices.json')
    }
}

# voices.json に、同梱の声(claude)以外の別名が足してあれば、引き継げないので知らせる
function Warn-VoiceAliases([string]$file) {
    if (-not (Test-Path -LiteralPath $file)) { return }
    try {
        $extra = @((Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties.Name | Where-Object { $_ -ne 'claude' -and $_ -ne 'default' })
        if ($extra.Count -gt 0) { Say "  注意: 旧版の voices.json にあった別名($($extra -join ', '))は引き継げません。必要なら、新しい導入先の tts-server\voices\voices.json に手で足してください。" Yellow }
    } catch {}
}

function Copy-IfMissing([string]$src, [string]$dst) {
    if (-not (Test-Path -LiteralPath $dst)) { Copy-Item -LiteralPath $src -Destination $dst; return $true }
    return $false
}

function Read-Marker {
    foreach ($m in @($Marker, $LegacyMarker)) {   # 旧名の目印があれば、旧版の導入先をそのまま更新する
        if (Test-Path -LiteralPath $m) { try { return (Get-Content -LiteralPath $m -Raw | ConvertFrom-Json) } catch {} }
    }
    return $null
}

function Write-Marker($state) {
    $o = [ordered]@{
        name = $ProductName; installDir = $InstallDir
        version = (Get-Content (Join-Path $SetupDir 'version.txt') -Raw).Trim()
        installedAt = (Get-Date).ToString('s'); speakOffByInstaller = [bool]$state
    }
    [IO.File]::WriteAllText($Marker, ($o | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))
    Remove-Item -LiteralPath $LegacyMarker -Force -ErrorAction SilentlyContinue   # 旧名の目印は、新しい目印に置き換える
}

try {
    Say '=== vscode-voice-chat インストーラー ===' Cyan
    Say "導入先: $InstallDir"

    # ---------------------------------------------------------------- 0. 確認
    $Stage = '事前確認'
    if (-not [Environment]::Is64BitOperatingSystem) { Fail '64ビット版の Windows が必要です。' }
    if ([Environment]::OSVersion.Version.Major -lt 10) { Fail 'Windows 10 以降が必要です。' }
    if (-not (Test-Path (Join-Path $Payload 'voice\listen.py'))) { Fail "配布物の payload が見つかりません: $Payload  (zip を展開したフォルダのまま実行してください)" }
    if ($InstallDir.Length -le 3) { Fail "導入先にドライブの直下は指定できません: $InstallDir" }
    if ($InstallDir -match '[^\x00-\x7F]') { Say '注意: 導入先のパスに日本語などが含まれています。うまく動かないときは -InstallDir で英数字だけの場所を指定してください。' Yellow }
    if ((Test-Path $InstallDir) -and -not (Test-Path $Marker) -and -not (Test-Path $LegacyMarker) -and @(Get-ChildItem -Force $InstallDir).Count -gt 0) {
        Fail "導入先が空ではなく、このインストーラーが作ったフォルダでもありません: $InstallDir  (別のフォルダを -InstallDir で指定してください)"
    }

    $gpu = Get-Gpu
    $installTts = -not $NoTts
    if ($NoTts) {
        Say '読み上げは入れません(-NoTts)。音声入力だけを入れます。'
    } elseif (-not $gpu) {
        Say 'NVIDIA の GPU が見つかりません(nvidia-smi が使えません)。読み上げは入れず、音声入力だけを入れます。' Yellow
        $installTts = $false
    } else {
        Say ("GPU: {0}(メモリ {1:N1} GB、ドライバ {2})" -f $gpu.Name, ($gpu.MemMiB / 1024), $gpu.Driver)
        if ($gpu.Cap -and $gpu.Cap -lt 7.0) {
            Say "この GPU(演算能力 $($gpu.Cap))は、読み上げが使う PyTorch(CUDA 12.8)の対象外のおそれがあるため、読み上げは入れません。" Yellow
            $installTts = $false
        } elseif ($gpu.MemMiB -lt 7500) {
            Say '警告: GPU のメモリが 8GB 未満です。読み上げは約2〜6GB を使うため、他の用途と同時だと足りなくなることがあります。' Yellow
        }
    }
    $needGb = Get-NeedGb $installTts   # 済んだ段階は数えない
    $root = [IO.Path]::GetPathRoot($InstallDir)
    if ($root -notlike '\\*') {
        $freeGb = (New-Object IO.DriveInfo $root).AvailableFreeSpace / 1GB
        Say ("空き容量: {0:N1} GB(これから必要な目安 {1:N1} GB。済んだ段階は数えません)" -f $freeGb, $needGb)
        if ($freeGb -lt $needGb) { Fail ("ドライブ $root の空き容量が足りません(これから必要な目安 {0:N1} GB、空き {1:N1} GB)。" -f $needGb, $freeGb) }
    }
    $prev = Read-Marker
    $speakOff = [bool]($prev -and $prev.speakOffByInstaller)
    $legacyDir = Find-LegacyDir
    if ($legacyDir) {
        Say "旧名(vscalude-voice)で入れた環境が見つかりました: $legacyDir" Yellow
        Say '  新しい導入先へ設定を引き継ぎ、導入が終わったあとで旧版を削除します(旧版のフックなどは置き換えます)。'
        if (-not $prev) {
            try { $speakOff = [bool](Get-Content -LiteralPath (Join-Path $legacyDir ".$LegacyName-install.json") -Raw | ConvertFrom-Json).speakOffByInstaller } catch {}
        }
    }

    New-Item -ItemType Directory -Force $InstallDir | Out-Null
    Write-Marker $speakOff   # 以後、途中で止まってもアンインストールできる
    foreach ($v in 'VIRTUAL_ENV', 'PYTHONHOME', 'PYTHONPATH', 'UV_PROJECT_ENVIRONMENT') { Remove-Item "env:$v" -ErrorAction SilentlyContinue }
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $InstallDir 'python'
    $env:UV_CACHE_DIR = Join-Path $InstallDir 'cache\uv'
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    $env:UV_HTTP_TIMEOUT = '300'
    $env:UV_NO_CONFIG = '1'
    $env:GIT_TERMINAL_PROMPT = '0'

    # ---------------------------------------------------------------- 1. ファイル
    Step 1 'プログラムの配置'
    Stop-Manager
    if ($legacyDir) { Stop-Manager $legacyDir }   # 旧版の管理プロセスも止める(同じ名前のミューテックスを使うため、残ると新しい版が起動できない)
    $newConfig = $false
    New-Item -ItemType Directory -Force (Join-Path $InstallDir 'voice') | Out-Null
    if ($legacyDir) { Import-Legacy $legacyDir }
    # 同梱するファイルは build.ps1 の許可リストだけで決める。ここに一覧を持つと、足し忘れで導入先に届かなくなる(wake.py で起きた)
    foreach ($f in Get-ChildItem (Join-Path $Payload 'voice') -File | Where-Object { $_.Name -ne 'config.json' }) {
        Copy-Item -Force $f.FullName (Join-Path $InstallDir "voice\$($f.Name)")   # 標準の辞書も毎回上書きする
    }
    # 利用者が直す設定は、あれば上書きしない
    $newConfig = Copy-IfMissing (Join-Path $Payload 'voice\config.json') (Join-Path $InstallDir 'voice\config.json')
    # 自分用の辞書は、なければ空で作る。あれば(旧版の写しも含め)触らない
    $userReadings = Join-Path $InstallDir 'voice\readings.json'
    if (-not (Test-Path -LiteralPath $userReadings)) { [IO.File]::WriteAllText($userReadings, "{}`n", (New-Object Text.UTF8Encoding($false))) }
    $voices = Join-Path $InstallDir 'tts-server\voices'
    New-Item -ItemType Directory -Force $voices | Out-Null
    foreach ($f in Get-ChildItem (Join-Path $Payload 'tts-server\voices') -File) { [void](Copy-IfMissing $f.FullName (Join-Path $voices $f.Name)) }
    # 声のIDを claude から default に改名した。旧版をその場で更新するときは、旧い別名と見本を新しいものに替える
    $vj = Join-Path $voices 'voices.json'
    if (Test-Path -LiteralPath $vj) {
        try {
            $names = @((Get-Content -LiteralPath $vj -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties.Name)
            if (($names -contains 'claude') -and -not ($names -contains 'default')) {
                Warn-VoiceAliases $vj
                Copy-Item -Force (Join-Path $Payload 'tts-server\voices\voices.json') $vj
                foreach ($f in Get-ChildItem -LiteralPath $voices -File | Where-Object { $_.Name -match '^claude_[0-2]\.wav$' }) { Remove-Item -LiteralPath $f.FullName -Force }
                Say '  声のID claude を default に替えました'
            }
        } catch { Say "  注意: voices.json を確認できませんでした: $($_.Exception.Message)" Yellow }
    }
    $dstSetup = Join-Path $InstallDir 'setup'
    New-Item -ItemType Directory -Force $dstSetup | Out-Null
    if ($SetupDir -ne $dstSetup) { Copy-Item -Force (Join-Path $SetupDir '*') $dstSetup }
    # uninstall.cmd は、zip では最上位(_files の1つ上)、導入先から動かしたときは setup の1つ上にある
    $unCmd = @((Join-Path (Split-Path $SetupDir -Parent) 'uninstall.cmd'), (Join-Path (Split-Path (Split-Path $SetupDir -Parent) -Parent) 'uninstall.cmd')) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if ($unCmd -and $unCmd -ne (Join-Path $InstallDir 'uninstall.cmd')) { Copy-Item -Force $unCmd (Join-Path $InstallDir 'uninstall.cmd') }
    Say '  配置しました'

    # ---------------------------------------------------------------- 2. uv
    Step 2 "uv $UvVersion の取得"
    $uvExe = Join-Path $InstallDir 'tools\uv\uv.exe'
    if ((Test-Done 'uv' $UvVersion) -and (Test-Path $uvExe)) {
        Say '  済み'
    } else {
        $zip = Join-Path $Downloads 'uv.zip'
        Get-Verified $UvUrl $zip $UvSha
        $dst = Join-Path $InstallDir 'tools\uv'
        New-Item -ItemType Directory -Force $dst | Out-Null
        Expand-Archive -LiteralPath $zip -DestinationPath $dst -Force
        if (-not (Test-Path $uvExe)) { Fail 'uv.exe が見つかりません' }
        Set-Done 'uv' $UvVersion
    }

    # ---------------------------------------------------------------- 3. Python
    Step 3 "Python $PythonSpec の導入(uv が導入先の中に入れます。PC の Python は使いません)"
    if (Test-Done 'python' $PythonSpec) { Say '  済み' } else {
        # PC の PATH(~\.local\bin)やレジストリには何も足さない
        Run $uvExe @('python', 'install', '--no-bin', '--no-registry', $PythonSpec)
        Set-Done 'python' $PythonSpec
    }

    # ---------------------------------------------------------------- 4. 音声入力の環境
    Step 4 '音声入力の環境(.venv)'
    $venvPy = Join-Path $InstallDir '.venv\Scripts\python.exe'
    $reqFile = Join-Path $SetupDir 'requirements.txt'
    $reqKey = Get-Sha $reqFile
    if ((Test-Done 'venv' $reqKey) -and (Test-Path $venvPy)) { Say '  済み' } else {
        Run $uvExe @('venv', (Join-Path $InstallDir '.venv'), '--python', $PythonSpec, '--allow-existing')
        Run $uvExe @('pip', 'install', '--python', $venvPy, '--require-hashes', '-r', $reqFile)
        if (-not (Test-Path (Join-Path $InstallDir '.venv\Scripts\pythonw.exe'))) { Fail 'pythonw.exe が見つかりません(フックが使います)' }
        Set-Done 'venv' $reqKey
    }

    # ---------------------------------------------------------------- 5. 音声認識モデル
    Step 5 '音声認識モデル Parakeet(約490MB)'
    $modelOut = Join-Path $InstallDir 'voice\models\parakeet-ja'
    if ((Test-Done 'parakeet' $ModelSha) -and (Test-Path (Join-Path $modelOut 'model.int8.onnx'))) { Say '  済み' } else {
        $tar = Join-Path $Downloads 'parakeet.tar.bz2'
        Get-Verified $ModelUrl $tar $ModelSha
        $tmp = Join-Path $StateDir 'parakeet-extract'
        Remove-Tree $tmp
        New-Item -ItemType Directory -Force $tmp, $modelOut | Out-Null
        Say '  展開しています(1分ほどかかります)'
        # PATH にある別の tar(Git 付属など)ではなく、Windows 標準の tar を使う
        Run (Join-Path $env:SystemRoot 'System32\tar.exe') @('-xjf', $tar, '-C', $tmp, '--include', "$ModelDir/model.int8.onnx", '--include', "$ModelDir/tokens.txt")
        foreach ($f in 'model.int8.onnx', 'tokens.txt') {
            $src = Join-Path $tmp "$ModelDir\$f"
            if (-not (Test-Path $src)) { Fail "モデルの中に $f がありません" }
            Move-Item -Force $src (Join-Path $modelOut $f)
        }
        Remove-Tree $tmp
        Set-Done 'parakeet' $ModelSha
    }

    # ---------------------------------------------------------------- 6. 読み上げ
    $ttsPy = Join-Path $InstallDir 'tts-server\server\.venv\Scripts\python.exe'
    if (-not $installTts) {
        Step 6 '読み上げ(入れません)'
    } else {
        Step 6 '読み上げ Irodori-TTS(数GBのダウンロードで、10分以上かかることがあります)'
        # git: PC にあればそれを使い、なければ導入先に MinGit を置く(uv.lock に git の依存があるため必要)
        if (-not (Get-Command git.exe -ErrorAction SilentlyContinue)) {
            $gitDir = Join-Path $InstallDir 'tools\mingit'
            if (-not (Test-Done 'mingit' $MinGitSha) -or -not (Test-Path (Join-Path $gitDir 'cmd\git.exe'))) {
                $zip = Join-Path $Downloads 'mingit.zip'
                Get-Verified $MinGitUrl $zip $MinGitSha
                Remove-Tree $gitDir
                Expand-Archive -LiteralPath $zip -DestinationPath $gitDir -Force
                Set-Done 'mingit' $MinGitSha
            }
            $env:PATH = (Join-Path $gitDir 'cmd') + ';' + $env:PATH   # このインストーラーの実行中だけ
            Say "  git: 導入先の MinGit を使います"
        } else {
            Say "  git: PC のものを使います"
        }
        $srv = Join-Path $InstallDir 'tts-server\server'
        New-Item -ItemType Directory -Force $srv | Out-Null
        if (Test-Done 'tts-src' $TtsCommit) { Say '  サーバーのソース: 済み' } else {
            Say "  サーバーのソースを取得します(コミット $($TtsCommit.Substring(0, 7)))"
            if (-not (Test-Path (Join-Path $srv '.git'))) { Run git @('-C', $srv, 'init', '-q') }
            if (@(& git -C $srv remote) -contains 'origin') { Run git @('-C', $srv, 'remote', 'set-url', 'origin', $TtsRepo) }
            else { Run git @('-C', $srv, 'remote', 'add', 'origin', $TtsRepo) }
            Run git @('-C', $srv, 'fetch', '-q', '--depth', '1', 'origin', $TtsCommit)
            Run git @('-C', $srv, '-c', 'advice.detachedHead=false', 'checkout', '-q', '-f', $TtsCommit)
            $head = (& git -C $srv rev-parse HEAD).Trim()
            if ($head -ne $TtsCommit) { Fail "取得したコミットが違います: $head" }
            if (-not (Test-Path (Join-Path $srv 'uv.lock'))) { Fail 'uv.lock がありません' }
            Set-Done 'tts-src' $TtsCommit
        }
        # 今の環境と同じ内容(秘密は含まない)。voices はサーバーの1つ上の tts-server\voices
        $envText = @(
            'IRODORI_HOST=127.0.0.1', 'IRODORI_PORT=8088',
            'IRODORI_HF_CHECKPOINT=Aratako/Irodori-TTS-v5-Small-Quantized/int8-weight-only',
            'IRODORI_MODEL_PRECISION=bf16', 'IRODORI_PRELOAD=true', 'IRODORI_VOICES_DIR=../voices',
            'IRODORI_DEFAULT_VOICE=default', 'IRODORI_ALLOW_NO_REF_VOICE=false') -join "`n"
        [IO.File]::WriteAllText((Join-Path $srv '.env'), $envText + "`n", (New-Object Text.UTF8Encoding($false)))

        $syncKey = "$TtsCommit-cu128-$PythonSpec"
        if ((Test-Done 'tts-venv' $syncKey) -and (Test-Path $ttsPy)) { Say '  サーバーの環境: 済み' } else {
            Say '  サーバーの環境を作ります(PyTorch などで約3GB。時間がかかります)'
            Push-Location $srv
            try { Run $uvExe @('sync', '--frozen', '--extra', 'cu128', '--python', $PythonSpec) } finally { Pop-Location }
            Set-Done 'tts-venv' $syncKey
        }

        $env:HF_HOME = Join-Path $InstallDir 'tts-server\hf'
        $env:PYTHONUTF8 = '1'
        $hfKey = (Get-Sha (Join-Path $SetupDir 'hf_fetch.py'))
        if (Test-Done 'tts-models' $hfKey) { Say '  モデル: 済み' } else {
            Say '  モデルを取得します(約1.9GB)'
            Run $ttsPy @((Join-Path $SetupDir 'hf_fetch.py'))
            Set-Done 'tts-models' $hfKey
        }
        Say '  モデルがオフラインで見つかるか確認します'
        Run $ttsPy @((Join-Path $SetupDir 'hf_fetch.py'), '--verify')
    }

    # ---------------------------------------------------------------- 7. 設定
    Step 7 '設定の追記(Claude Code と Copilot Chat のフック、VS Code のキー割り当て)'
    $cfg = Join-Path $InstallDir 'voice\config.json'
    $ttsReady = $installTts -and (Test-Path $ttsPy)
    if (-not $ttsReady) {
        if ($newConfig) { Run $venvPy @((Join-Path $SetupDir 'userconfig.py'), 'speak', '--file', $cfg, '--value', 'false'); $speakOff = $true }
        else { Say '  config.json は直された設定を尊重して、speak は触りません' }
    } elseif ($speakOff) {
        Run $venvPy @((Join-Path $SetupDir 'userconfig.py'), 'speak', '--file', $cfg, '--value', 'true'); $speakOff = $false
    }
    Write-Marker $speakOff
    $uc = Join-Path $SetupDir 'userconfig.py'
    & $venvPy $uc voice-migrate --file $cfg   # 旧い設定の声のID(claude)を default に直す
    & $venvPy $uc hooks-add --settings $SettingsPath --install-dir $InstallDir
    if ($LASTEXITCODE -ne 0) { Fail "$SettingsPath を書き換えられませんでした。上の表示のとおり、直してからもう一度実行してください。" }
    # Copilot Chat のフック。Copilot を使わない人にも害はないので常に登録する(-NoTts でも、管理プロセスの起動に要る)
    & $venvPy $uc copilot-add --file $CopilotHooksPath --install-dir $InstallDir
    if ($LASTEXITCODE -ne 0) { Say "  注意: Copilot Chat のフックを書けませんでした($CopilotHooksPath)。Copilot Chat では読み上げと音声入力が使えません(Claude Code には影響しません)。" Yellow }
    # 旧名のフックのファイルは、二重に読み上げないよう取り除く(音声チャットのフックだと確かめられたものだけ)
    & $venvPy $uc copilot-remove-legacy --file $LegacyCopilotHooksPath
    & $venvPy $uc key-add --file $KeybindingsPath
    $keyRc = $LASTEXITCODE
    if ($keyRc -ne 0) { Say '  注意: キー割り当ては自動で追加できませんでした。上の内容を手で足してください(足さないと、音声入力の文字がチャット欄に入りません。F12 は Claude Code、F11 は Copilot Chat 用です)。' Yellow }

    # 設定画面のショートカット(作れなくても導入は失敗にしない)
    $shortcut = $null
    try {
        $pyw = Join-Path $InstallDir '.venv\Scripts\pythonw.exe'
        New-Item -ItemType Directory -Force $StartMenuDir | Out-Null
        $lnk = Join-Path $StartMenuDir '音声チャットの設定.lnk'
        $sh = New-Object -ComObject WScript.Shell
        $sc = $sh.CreateShortcut($lnk)
        if ($legacyDir -and $sc.TargetPath -and ([IO.Path]::GetFullPath($sc.TargetPath).StartsWith($legacyDir + '\', [StringComparison]::OrdinalIgnoreCase))) {
            Say '  旧版を指していたスタートメニューのショートカットを置き換えます'
        }
        $sc.TargetPath = $pyw
        $sc.Arguments = '"' + (Join-Path $InstallDir 'voice\settings_app.py') + '"'
        $sc.WorkingDirectory = $InstallDir
        $sc.Description = '音声チャットの設定(声・速さ・音量・読み方の辞書など)'
        $sc.Save()
        $shortcut = $lnk
        Say "  スタートメニューに「音声チャットの設定」を作りました"
    } catch {
        Say "  注意: スタートメニューのショートカットを作れませんでした($($_.Exception.Message))。設定画面は、$InstallDir\.venv\Scripts\pythonw.exe に voice\settings_app.py を渡して開けます。" Yellow
    }

    # ---------------------------------------------------------------- 8. 後片付け
    Step 8 '後片付け'
    Remove-Tree $Downloads
    Remove-Tree (Join-Path $InstallDir 'cache')
    Remove-Item (Join-Path $StateDir 'parakeet-extract') -Recurse -Force -ErrorAction SilentlyContinue

    $m = $null
    # ミューテックス名は旧版と共通のまま(旧版の管理プロセスと新しい版が同時に動かないよう、名前を変えない)
    $managerOther = [Threading.Mutex]::TryOpenExisting('vscalude-voice-manager', [ref]$m)
    if ($m) { $m.Dispose() }
    $mine = Test-Path (Join-Path $InstallDir 'voice\.manager.pid')
    if ($managerOther -and -not $mine) {
        Say '注意: 別の場所の音声チャットが動作中です。そちらが止まるまで、この導入先は起動しません。' Yellow
        Say '  VS Code を閉じて30秒ほど待つか、そちらの voice\start.py --stop を実行してください。' Yellow
    }

    # 旧版の導入先を消す(新しい版の設定まで済んだので)。消した・消せなかったを画面に出す
    if ($legacyDir) {
        if ($InstallDir.StartsWith($legacyDir + '\', [StringComparison]::OrdinalIgnoreCase)) {
            Say "旧版の導入先は新しい導入先を含むので、消しません: $legacyDir" Yellow
        } else {
            foreach ($p in @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($legacyDir + '\', [StringComparison]::OrdinalIgnoreCase) })) {
                Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
            }
            Start-Sleep -Seconds 1
            Remove-Tree $legacyDir
            if (Test-Path -LiteralPath $legacyDir) {
                Say "旧版の導入先を消せませんでした(使用中の可能性があります。VS Code を閉じてから手で削除してください): $legacyDir" Yellow
            } else {
                Say "旧版の導入先を削除しました: $legacyDir" Green
            }
        }
    }

    $size = (Get-ChildItem -LiteralPath $InstallDir -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1GB
    Say ''
    Say ("完了しました。(所要 {0:mm\:ss}、導入先の大きさ {1:N1} GB)" -f $Clock.Elapsed, $size) Green
    if ($ttsReady) { Say '読み上げ: 入りました。' } else { Say '読み上げ: 入れていません。音声入力だけが使えます(config.json の speak は false です)。' }
    Say ('VS Code で Claude Code の会話を始めると、音声チャットが自動で起動します' + $(if ($ttsReady) { '(読み上げの準備完了まで約30秒)。' } else { '。' }))
    if ($shortcut) { Say '設定(声・速さ・音量・読み方の辞書など)は、スタートメニューの「音声チャットの設定」から変えられます。' }
    Say "使い方・設定・消し方は、展開したフォルダの『導入と使い方ガイド.pdf』を見てください。消すときは $InstallDir\uninstall.cmd です。"
    exit 0
} catch {
    Say ''
    Say "[失敗] 段階「$Stage」で失敗しました。" Red
    Say "  $($_.Exception.Message)" Red
    Say 'もう一度 install.cmd を実行すると、済んだ段階は飛ばして続きから進みます。' Yellow
    exit 1
}
