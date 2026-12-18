# 配布用の zip(dist\vscode-voice-chat-<版>.zip)を作る。PowerShell 5.1 で動く。
# 入れるものは下の許可リストだけ。ログ・状態ファイル・モデル・.venv・hf・cache・個人用の設定は入らない。
[CmdletBinding()]
param([string]$Output, [string]$Version)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
# 版は、-Version、HEAD に付いた v* のタグ、dev-日時 の順で決める。zip の名前と setup\version.txt で同じ値にする
$ver = $null
if ($Version) {
    $ver = $Version -replace '^v', ''
} else {
    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($git) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'   # リポジトリでないときの stderr で止まらないように
        try {
            $tag = & $git.Source -C $repo describe --tags --exact-match HEAD 2>$null
            if ($LASTEXITCODE -eq 0 -and "$tag" -match '^v') { $ver = ("$tag").Trim() -replace '^v', '' }
        } catch { } finally { $ErrorActionPreference = $prev }
    }
}
if (-not $ver) { $ver = 'dev-' + (Get-Date).ToString('yyyyMMdd-HHmm') }
if ($ver -notmatch '^\d+\.\d+\.\d+([-+.][0-9A-Za-z.-]+)?$' -and $ver -notmatch '^dev-\d{8}-\d{4}$') {
    throw "版の形式が正しくありません: $ver (例: 0.0.1)"
}
$version = $ver   # 以降は小文字の $version を使う(PowerShell は大文字小文字を区別しないので、-Version の値と同じ変数)
$defaultOutput = -not $Output
if ($defaultOutput) { $Output = Join-Path $repo "dist\vscode-voice-chat-$version.zip" }
$stage = Join-Path ([IO.Path]::GetTempPath()) ('vscode-voice-chat-build-' + [guid]::NewGuid().ToString('N').Substring(0, 8))

# 配布物の中の場所 = リポジトリの中の場所
$allow = [ordered]@{}
# readings.json(自分用の辞書)は入れない。install.ps1 が、なければ空で作る
# install.ps1 は payload\voice の全ファイル(config.json を除く)を導入先へコピーする。導入先に届けるファイルはこのリストだけで決まる
foreach ($f in 'common.py', 'clipboard.py', 'listen.py', 'wake.py', 'speak.py', 'start.py', 'copilot_hook.py', 'settings_app.py', 'settings.html', 'readings-default.json') {
    $allow["_files/payload/voice/$f"] = Join-Path $repo "voice\$f"
}
# 初期設定は installer\config.default.json。開発元が設定画面で voice\config.json を変えても、配布の初期値は変わらない
$allow['_files/payload/voice/config.json'] = Join-Path $PSScriptRoot 'config.default.json'
$devConfig = Join-Path $repo 'voice\config.json'
if (Test-Path -LiteralPath $devConfig) {
    $a = @((Get-Content -LiteralPath (Join-Path $PSScriptRoot 'config.default.json') -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties.Name | Sort-Object)
    $b = @((Get-Content -LiteralPath $devConfig -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties.Name | Sort-Object)
    $diff = Compare-Object $a $b
    if ($diff) {
        throw ("installer\config.default.json と voice\config.json で項目名が違います。揃えてから作り直してください: " +
            (($diff | ForEach-Object { '{0}({1})' -f $_.InputObject, $(if ($_.SideIndicator -eq '<=') { '配布側だけ' } else { '開発側だけ' }) }) -join ', '))
    }
}
$voicesJson = Join-Path $repo 'tts-server\voices\voices.json'
$allow['_files/payload/tts-server/voices/voices.json'] = $voicesJson
# 声の見本は、voices.json が参照する wav と、設定画面で選べる声(female_*.wav)
foreach ($w in 'female_standard.wav', 'female_mature.wav', 'female_announcer.wav', 'female_soft.wav') {
    $allow["_files/payload/tts-server/voices/$w"] = Join-Path $repo "tts-server\voices\$w"
}
# voices.json が参照する wav
foreach ($v in (Get-Content $voicesJson -Raw -Encoding UTF8 | ConvertFrom-Json).PSObject.Properties) {
    foreach ($w in $v.Value.ref_wavs) { $allow["_files/payload/tts-server/voices/$w"] = Join-Path $repo "tts-server\voices\$w" }
}
foreach ($f in 'install.ps1', 'uninstall.ps1', 'userconfig.py', 'hf_fetch.py', 'requirements.txt') {
    $allow["_files/setup/$f"] = Join-Path $PSScriptRoot $f
}
foreach ($f in 'install.cmd', 'uninstall.cmd', 'README.md', '導入と使い方ガイド.pdf') { $allow[$f] = Join-Path $PSScriptRoot $f }
# LICENSE は zip の直下に入れる。著作権者が仮の文字のままなら、配らないよう止める
$licenseSrc = Join-Path $repo 'LICENSE'
if (-not (Test-Path -LiteralPath $licenseSrc)) { throw "LICENSE がありません: $licenseSrc" }
if ((Get-Content -LiteralPath $licenseSrc -Raw -Encoding UTF8) -match '\{\{COPYRIGHT_HOLDER\}\}') {
    throw 'LICENSE の著作権者が仮の文字({{COPYRIGHT_HOLDER}})のままです。著作権者の名前に置き換えてから作り直してください。zip は作りません。'
}
$allow['LICENSE'] = $licenseSrc

try {
    foreach ($k in $allow.Keys) {
        $src = $allow[$k]
        if (-not (Test-Path -LiteralPath $src)) { throw "許可リストのファイルがありません: $src" }
        $dst = Join-Path $stage $k
        New-Item -ItemType Directory -Force (Split-Path $dst -Parent) | Out-Null
        Copy-Item -LiteralPath $src -Destination $dst
    }
    [IO.File]::WriteAllText((Join-Path $stage '_files\setup\version.txt'), $version + "`n")

    # 日本語を含む ps1 は、PowerShell 5.1 が文字コードを読み違えないよう BOM 付き UTF-8 にする
    foreach ($f in Get-ChildItem (Join-Path $stage '_files\setup') -Filter *.ps1) {
        $bytes = [IO.File]::ReadAllBytes($f.FullName)
        if (-not ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)) {
            [IO.File]::WriteAllBytes($f.FullName, [byte[]](0xEF, 0xBB, 0xBF) + $bytes)
        }
    }

    # 個人のパスや名前が混ざっていないこと
    # wav と pdf はバイナリ(pdf の本文は圧縮されていて文字列検査が効かない)ので対象外。pdf の中身は作成時に確かめる
    # LICENSE だけは対象外にする(著作権者として個人名が入るのが正しいため)
    $bad = Get-ChildItem $stage -Recurse -File | Where-Object { $_.Extension -notin '.wav', '.pdf' -and $_.FullName -ne (Join-Path $stage 'LICENSE') } |
        Select-String -Pattern 'C:\\Users\\', 'c:\\works', 'c:/works', 'matsui' -SimpleMatch:$false -List
    if ($bad) { throw ("個人のパスや名前が含まれています: " + (($bad | ForEach-Object { $_.Path }) -join ', ')) }

    New-Item -ItemType Directory -Force (Split-Path $Output -Parent) | Out-Null
    if (Test-Path $Output) { Remove-Item $Output -Force }
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::Open($Output, 'Create')
    try {
        foreach ($k in $allow.Keys) {   # 区切りは / (展開ツールによっては \ だと階層にならない)
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $stage $k), $k, 'Optimal')
        }
        [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $stage '_files\setup\version.txt'), '_files/setup/version.txt', 'Optimal')
    } finally { $zip.Dispose() }

    $zip = [IO.Compression.ZipFile]::OpenRead($Output)
    try { $zip.Entries | ForEach-Object { '{0,10:N0}  {1}' -f $_.Length, $_.FullName } } finally { $zip.Dispose() }
    '{0}  ({1:N1} MB, version {2})' -f $Output, ((Get-Item $Output).Length / 1MB), $version
    # 既定の出力のときだけ、dist に最新の1つを残す(-Output 指定では他を消さない)
    if ($defaultOutput) {
        foreach ($old in Get-ChildItem (Split-Path $Output -Parent) -Filter 'vscode-voice-chat*.zip' -File) {
            if ($old.FullName -ne (Get-Item $Output).FullName) { Remove-Item -LiteralPath $old.FullName -Force; '古い zip を消しました: ' + $old.Name }
        }
    }
} finally {
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
}
