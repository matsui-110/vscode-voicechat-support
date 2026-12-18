# vscode-voice-chat のアンインストーラー(旧名 vscalude-voice の導入先も消せる)。uninstall.cmd から呼ばれる(PowerShell 5.1 で動く)。
# 管理プロセスの停止、フックとキー割り当ての削除、導入先の削除を行う。
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'vscode-voice-chat'),
    # 試験用: ユーザー設定の場所を差し替える
    [string]$SettingsPath = (Join-Path $env:USERPROFILE '.claude\settings.json'),
    [string]$KeybindingsPath = (Join-Path $env:APPDATA 'Code\User\keybindings.json'),
    [string]$CopilotHooksPath = (Join-Path $env:USERPROFILE '.copilot\hooks\vscode-voice-chat.json'),
    # 試験用: 旧名の既定の導入先(-InstallDir を指定せず、新しい名前の導入先がないときに、ここを対象にする)
    [string]$LegacyDefaultDir = (Join-Path $env:LOCALAPPDATA 'vscalude-voice'),
    # 試験用: 設定画面のショートカットがある場所を差し替える
    [string]$StartMenuDir = [Environment]::GetFolderPath('Programs'),
    [switch]$Relaunched
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$Stage = '確認'

function Say([string]$m, [string]$color = '') {
    if ($color) { Write-Host $m -ForegroundColor $color } else { Write-Host $m }
}
function Remove-Tree([string]$p) {
    if (Test-Path -LiteralPath $p) { & cmd.exe /c rd /s /q ('"\\?\' + $p + '"') }
}

try {
    # 消すフォルダが現在地だと消せない。Set-Location では、プロセスの現在地が変わらない
    Set-Location $env:TEMP
    [IO.Directory]::SetCurrentDirectory($env:TEMP)
    $InstallDir = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
    # 旧名(vscalude-voice)で入れたものも対象にする。-InstallDir を指定せず、新しい名前の導入先がなければ、旧名の既定の場所を使う
    $legacyDefault = [IO.Path]::GetFullPath($LegacyDefaultDir).TrimEnd('\')
    if (-not $PSBoundParameters.ContainsKey('InstallDir') -and -not (Test-Path -LiteralPath (Join-Path $InstallDir '.vscode-voice-chat-install.json')) `
            -and (Test-Path -LiteralPath (Join-Path $legacyDefault '.vscalude-voice-install.json'))) {
        $InstallDir = $legacyDefault
    }
    $marker = $null
    foreach ($pair in @(@('.vscode-voice-chat-install.json', 'vscode-voice-chat'), @('.vscalude-voice-install.json', 'vscalude-voice'))) {
        $m = Join-Path $InstallDir $pair[0]
        if (-not (Test-Path -LiteralPath $m)) { continue }
        $info = $null
        try { $info = Get-Content -LiteralPath $m -Raw | ConvertFrom-Json } catch {}
        # 目印の名前と場所が合うものだけ(-InstallDir に無関係なフォルダを渡されたときの保険)
        if ($info -and $info.name -eq $pair[1] -and ([IO.Path]::GetFullPath($info.installDir).TrimEnd('\') -eq $InstallDir)) { $marker = $m; break }
    }
    $markerNames = @('.vscode-voice-chat-install.json', '.vscalude-voice-install.json')
    if (-not $marker) {
        throw "ここは vscode-voice-chat(旧名 vscalude-voice を含む)の導入先ではないので、何も消しません: $InstallDir`n  (インストーラーが置く .vscode-voice-chat-install.json がありません)"
    }
    Say "導入先: $InstallDir"

    # 導入先の中から動いているときは、自分自身を消せるよう、一時フォルダの複製から再実行する
    $here = $PSScriptRoot.TrimEnd('\')
    if (-not $Relaunched -and $here.StartsWith($InstallDir, [StringComparison]::OrdinalIgnoreCase)) {
        $tmp = Join-Path $env:TEMP ('vscode-voice-chat-uninstall-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        New-Item -ItemType Directory $tmp | Out-Null
        Copy-Item -Force (Join-Path $here '*') $tmp
        & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $tmp 'uninstall.ps1') -InstallDir $InstallDir `
            -SettingsPath $SettingsPath -KeybindingsPath $KeybindingsPath -CopilotHooksPath $CopilotHooksPath -StartMenuDir $StartMenuDir -Relaunched
        $rc = $LASTEXITCODE
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        exit $rc
    }
    $uc = Join-Path $PSScriptRoot 'userconfig.py'
    if (-not (Test-Path $uc)) { $uc = Join-Path $InstallDir 'setup\userconfig.py' }

    # Python: 導入先の .venv、なければ uv が入れた Python
    $py = Join-Path $InstallDir '.venv\Scripts\python.exe'
    if (-not (Test-Path $py)) {
        $found = Get-ChildItem -LiteralPath (Join-Path $InstallDir 'python') -Filter python.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        $py = if ($found) { $found.FullName } else { $null }
    }

    $Stage = '音声チャットの停止'
    $pidFile = Join-Path $InstallDir 'voice\.manager.pid'
    if ((Test-Path $pidFile) -and (Test-Path (Join-Path $InstallDir '.venv\Scripts\python.exe'))) {
        # 止める対象は、この導入先の記録にある PID だけ
        & (Join-Path $InstallDir '.venv\Scripts\python.exe') (Join-Path $InstallDir 'voice\start.py') --stop
    }
    # 残っている、導入先のプログラム(読み上げ中の speak.py など)も終わらせる
    foreach ($p in @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path.StartsWith($InstallDir + '\', [StringComparison]::OrdinalIgnoreCase) })) {
        Say "  終了させます: $($p.ProcessName)(PID $($p.Id))"
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1

    $Stage = '設定の削除'
    if (-not $py) {
        throw "Python が見つからず、フックを消せません。導入先を消すとフックが残って壊れるため、何も消さずに止めます。`n  $SettingsPath から、$InstallDir を指す hooks を手で消してください。"
    }
    & $py $uc hooks-remove --settings $SettingsPath --install-dir $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "$SettingsPath を書き換えられませんでした。直してからもう一度実行してください(導入先はまだ消していません)。" }
    & $py $uc copilot-remove --file $CopilotHooksPath --install-dir $InstallDir
    if ($LASTEXITCODE -ne 0) { throw "$CopilotHooksPath を消せませんでした。直してからもう一度実行してください(導入先はまだ消していません)。" }
    # 旧名のフックのファイルが残っていれば、それも消す(音声チャットのフックだと確かめられたものだけ)
    $legacyHook = Join-Path (Split-Path $CopilotHooksPath -Parent) 'vscalude-voice.json'
    & $py $uc copilot-remove-legacy --file $legacyHook
    if ($LASTEXITCODE -ne 0) { Say "注意: 旧名のフック $legacyHook を消せませんでした。手で消してください。" Yellow }
    & $py $uc key-remove --file $KeybindingsPath
    if ($LASTEXITCODE -ne 0) { Say "注意: キー割り当て(Ctrl+Alt+Shift+F12 と F11)は自動で消せませんでした。$KeybindingsPath から手で消してください。" Yellow }

    # 設定画面のショートカットは、対象がこの導入先のものだけを消す
    $lnk = Join-Path $StartMenuDir '音声チャットの設定.lnk'
    if (Test-Path -LiteralPath $lnk) {
        try {
            $sc = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
            if ($sc.TargetPath -and ([IO.Path]::GetFullPath($sc.TargetPath).StartsWith($InstallDir + '\', [StringComparison]::OrdinalIgnoreCase))) {
                Remove-Item -LiteralPath $lnk -Force
                Say '  スタートメニューの「音声チャットの設定」を消しました'
            }
        } catch { Say "注意: スタートメニューのショートカットを確認できませんでした: $lnk" Yellow }
    }

    $Stage = '導入先の削除'
    foreach ($item in @(Get-ChildItem -LiteralPath $InstallDir -Force | Where-Object { $markerNames -notcontains $_.Name })) {
        if ($item.PSIsContainer) { Remove-Tree $item.FullName }   # rd は、ファイルを渡すとエラーになる
        if (Test-Path -LiteralPath $item.FullName) { Remove-Item -LiteralPath $item.FullName -Force -ErrorAction SilentlyContinue }
    }
    $left = @(Get-ChildItem -LiteralPath $InstallDir -Force | Where-Object { $markerNames -notcontains $_.Name })
    if ($left.Count -gt 0) {
        throw "消せないものが残りました(使用中の可能性があります。VS Code を閉じてからもう一度実行してください): $($left[0].FullName)"
    }
    foreach ($n in $markerNames) { Remove-Item -LiteralPath (Join-Path $InstallDir $n) -Force -ErrorAction SilentlyContinue }
    Remove-Item -LiteralPath $InstallDir -Force
    Say ''
    Say '削除しました。' Green
    exit 0
} catch {
    Say ''
    Say "[失敗] 段階「$Stage」: $($_.Exception.Message)" Red
    exit 1
}
