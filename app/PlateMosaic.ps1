# -*- coding: utf-8 -*-
# plate-mosaic-pro GUI: 자동 모자이크 + 수동 보정 (초보자용, 한국어)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$script:Root = Split-Path $PSScriptRoot -Parent
$script:Python = Join-Path $script:Root 'runtime\python.exe'
$script:Engine = Join-Path $script:Root 'plate_engine.py'
$script:Backend = Join-Path $script:Root 'manual_backend.py'
$script:LogDir = Join-Path $script:Root 'logs'
$script:LogFile = Join-Path $script:LogDir '실행기록.txt'
$script:VideoExts = @('.mp4', '.mov', '.mkv', '.avi', '.m4v', '.wmv')

function Write-Log([string]$msg) {
    try {
        if (!(Test-Path $script:LogDir)) { New-Item -ItemType Directory -Path $script:LogDir -Force | Out-Null }
        Add-Content -LiteralPath $script:LogFile -Encoding UTF8 `
            -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg)
    } catch { }
}
function Show-Error([string]$title, [string]$msg) {
    Write-Log "오류($title): $msg"
    [System.Windows.Forms.MessageBox]::Show(
        "$msg`r`n`r`n자세한 기록: $script:LogFile", $title,
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Warning) | Out-Null
}
foreach ($need in @($script:Python, $script:Engine, $script:Backend)) {
    if (!(Test-Path $need)) {
        Show-Error '실행 오류' "필요한 파일을 찾을 수 없습니다.`r`n$need`r`n`r`n프로그램 폴더 전체를 복사했는지 확인해 주세요."
        exit 1
    }
}

# ---------------------------------------------------------------- fonts/colors
$font = New-Object System.Drawing.Font('Malgun Gothic', 10)
$fontBig = New-Object System.Drawing.Font('Malgun Gothic', 13, [System.Drawing.FontStyle]::Bold)
$fontTitle = New-Object System.Drawing.Font('Malgun Gothic', 15, [System.Drawing.FontStyle]::Bold)
$accent = [System.Drawing.Color]::FromArgb(0, 102, 204)

function New-Button([string]$text, [int]$x, [int]$y, [int]$w, [int]$h, [bool]$primary = $false) {
    $b = New-Object System.Windows.Forms.Button
    $b.Text = $text; $b.SetBounds($x, $y, $w, $h); $b.Font = $font
    if ($primary) {
        $b.BackColor = $accent; $b.ForeColor = [System.Drawing.Color]::White
        $b.Font = $fontBig; $b.FlatStyle = 'Flat'
    }
    return $b
}
function New-Label([string]$text, [int]$x, [int]$y, [int]$w, [int]$h) {
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $text; $l.SetBounds($x, $y, $w, $h); $l.Font = $font
    return $l
}

# ---------------------------------------------------------------- async runner
$script:Job = $null   # @{Kind; Proc; Queue; OnLine; OnDone; Tag}
function Start-JobProcess([string]$kind, [string[]]$argList, [scriptblock]$onLine, [scriptblock]$onDone, $tag) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $script:Python
    $psi.Arguments = ($argList | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    $psi.WorkingDirectory = $script:Root
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $psi.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
    $psi.EnvironmentVariables['PYTHONUTF8'] = '1'
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $queue = New-Object 'System.Collections.Concurrent.ConcurrentQueue[string]'
    $null = Register-ObjectEvent -InputObject $proc -EventName OutputDataReceived -MessageData $queue `
        -Action { if ($null -ne $EventArgs.Data) { $Event.MessageData.Enqueue([string]$EventArgs.Data) } }
    $null = Register-ObjectEvent -InputObject $proc -EventName ErrorDataReceived -MessageData $queue `
        -Action { if ($null -ne $EventArgs.Data) { $Event.MessageData.Enqueue('[오류출력] ' + [string]$EventArgs.Data) } }
    [void]$proc.Start()
    $proc.BeginOutputReadLine(); $proc.BeginErrorReadLine()
    $script:Job = @{ Kind = $kind; Proc = $proc; Queue = $queue; OnLine = $onLine; OnDone = $onDone; Tag = $tag; Cancelled = $false }
    $script:JobTimer.Start()
}
function Stop-JobProcess {
    if ($script:Job -and !$script:Job.Proc.HasExited) {
        $script:Job.Cancelled = $true
        try { & taskkill.exe /T /F /PID $script:Job.Proc.Id 2>$null | Out-Null } catch { }
        try { $script:Job.Proc.Kill() } catch { }
    }
}
$script:JobTimer = New-Object System.Windows.Forms.Timer
$script:JobTimer.Interval = 200
$script:JobTimer.Add_Tick({
    $job = $script:Job
    if (!$job) { $script:JobTimer.Stop(); return }
    $line = $null
    while ($job.Queue.TryDequeue([ref]$line)) {
        Write-Log $line
        if ($job.OnLine) { & $job.OnLine $line }
    }
    if ($job.Proc.HasExited) {
        # drain remaining lines
        Start-Sleep -Milliseconds 150
        while ($job.Queue.TryDequeue([ref]$line)) {
            Write-Log $line
            if ($job.OnLine) { & $job.OnLine $line }
        }
        $script:JobTimer.Stop()
        $code = $job.Proc.ExitCode
        $cancelled = $job.Cancelled
        $onDone = $job.OnDone; $tag = $job.Tag
        $script:Job = $null
        Get-EventSubscriber | Where-Object { $_.SourceObject -eq $job.Proc } |
            ForEach-Object { Unregister-Event -SubscriptionId $_.SubscriptionId -ErrorAction SilentlyContinue }
        if ($onDone) { & $onDone $code $cancelled $tag }
    }
})

function Invoke-BackendSync([string[]]$argList) {
    $out = & $script:Python $script:Backend @argList 2>&1
    if ($LASTEXITCODE -ne 0) { throw (($out | ForEach-Object { $_.ToString() }) -join [Environment]::NewLine) }
    return @($out | ForEach-Object { $_.ToString() })
}

# ---------------------------------------------------------------- main form
$form = New-Object System.Windows.Forms.Form
$form.Text = '번호판 자동 모자이크'
$form.StartPosition = 'CenterScreen'
$form.Size = New-Object System.Drawing.Size(980, 760)
$form.MinimumSize = New-Object System.Drawing.Size(860, 640)
$form.Font = $font

$title = New-Label '자동차 번호판 자동 모자이크' 20 12 600 34
$title.Font = $fontTitle
$form.Controls.Add($title)
$subtitle = New-Label '영상을 넣고 큰 버튼만 누르면 번호판을 자동으로 가려줍니다. 영상은 이 컴퓨터 밖으로 나가지 않습니다.' 20 48 920 24
$subtitle.Anchor = 'Top,Left,Right'
$form.Controls.Add($subtitle)

$tabs = New-Object System.Windows.Forms.TabControl
$tabs.SetBounds(16, 80, 932, 600)
$tabs.Anchor = 'Top,Bottom,Left,Right'
$tabs.Font = $fontBig
$form.Controls.Add($tabs)

$disclaimer = New-Label '※ 자동 탐지가 모든 번호판을 100% 가린다고 보장하지 않습니다. 공유하기 전에 결과를 꼭 눈으로 확인하고, 놓친 곳은 [2. 수동 보정]에서 가려주세요.' 20 688 920 36
$disclaimer.Anchor = 'Bottom,Left,Right'
$disclaimer.ForeColor = [System.Drawing.Color]::FromArgb(160, 60, 0)
$form.Controls.Add($disclaimer)

# ================================================================ TAB 1: 자동
$tabAuto = New-Object System.Windows.Forms.TabPage
$tabAuto.Text = '1. 자동 모자이크'
$tabAuto.Font = $font
$tabs.TabPages.Add($tabAuto)

$step1 = New-Label '① 영상 고르기 — 아래 칸에 영상 파일을 끌어다 놓거나 [영상 추가]를 누르세요. 여러 개도 됩니다.' 16 12 880 24
$tabAuto.Controls.Add($step1)
$fileList = New-Object System.Windows.Forms.ListBox
$fileList.SetBounds(16, 40, 700, 150)
$fileList.Anchor = 'Top,Left,Right'
$fileList.Font = $font
$fileList.AllowDrop = $true
$tabAuto.Controls.Add($fileList)
$btnAdd = New-Button '영상 추가' 728 40 150 40
$btnAdd.Anchor = 'Top,Right'
$tabAuto.Controls.Add($btnAdd)
$btnRemove = New-Button '선택한 영상 빼기' 728 88 150 36
$btnRemove.Anchor = 'Top,Right'
$tabAuto.Controls.Add($btnRemove)
$btnClear = New-Button '목록 비우기' 728 132 150 36
$btnClear.Anchor = 'Top,Right'
$tabAuto.Controls.Add($btnClear)

$step2 = New-Label '② 결과 저장 폴더 (비워 두면 원본 옆에 _모자이크결과 폴더를 만들어 저장합니다)' 16 202 880 24
$tabAuto.Controls.Add($step2)
$outBox = New-Object System.Windows.Forms.TextBox
$outBox.SetBounds(16, 230, 700, 30)
$outBox.Anchor = 'Top,Left,Right'
$outBox.Font = $font
$tabAuto.Controls.Add($outBox)
$btnOut = New-Button '폴더 고르기' 728 228 150 34
$btnOut.Anchor = 'Top,Right'
$tabAuto.Controls.Add($btnOut)

$step3 = New-Label '③ 얼마나 꼼꼼하게 할까요?' 16 272 400 24
$tabAuto.Controls.Add($step3)
$modeFast = New-Object System.Windows.Forms.RadioButton
$modeFast.Text = '빠름 — 급할 때 (놓치는 번호판이 늘 수 있음)'
$modeFast.SetBounds(36, 300, 520, 26); $modeFast.Font = $font
$tabAuto.Controls.Add($modeFast)
$modeBalanced = New-Object System.Windows.Forms.RadioButton
$modeBalanced.Text = '보통 — 추천 (속도와 정확도의 균형)'
$modeBalanced.SetBounds(36, 328, 520, 26); $modeBalanced.Font = $font
$modeBalanced.Checked = $true
$tabAuto.Controls.Add($modeBalanced)
$modePrecise = New-Object System.Windows.Forms.RadioButton
$modePrecise.Text = '정밀 — 가장 꼼꼼함 (시간이 오래 걸림)'
$modePrecise.SetBounds(36, 356, 520, 26); $modePrecise.Font = $font
$tabAuto.Controls.Add($modePrecise)
$chkOverwrite = New-Object System.Windows.Forms.CheckBox
$chkOverwrite.Text = '이미 있는 결과 파일 덮어쓰기'
$chkOverwrite.SetBounds(600, 300, 300, 26); $chkOverwrite.Font = $font
$chkOverwrite.Checked = $true
$tabAuto.Controls.Add($chkOverwrite)
$chkKeepRes = New-Object System.Windows.Forms.CheckBox
$chkKeepRes.Text = '원본 해상도 유지 (기본: 너비 1280으로 줄여 저장)'
$chkKeepRes.SetBounds(600, 328, 340, 26); $chkKeepRes.Font = $font
$tabAuto.Controls.Add($chkKeepRes)

$btnStart = New-Button '▶  모자이크 시작' 16 396 420 58 $true
$tabAuto.Controls.Add($btnStart)
$btnCancel = New-Button '취소' 452 396 140 58
$btnCancel.Enabled = $false
$tabAuto.Controls.Add($btnCancel)
$btnOpenOut = New-Button '결과 폴더 열기' 608 396 170 58
$btnOpenOut.Enabled = $false
$tabAuto.Controls.Add($btnOpenOut)
$btnGoManual = New-Button '수동 보정으로 가기 →' 790 396 160 58
$btnGoManual.Enabled = $false
$tabAuto.Controls.Add($btnGoManual)

$progress = New-Object System.Windows.Forms.ProgressBar
$progress.SetBounds(16, 466, 934, 26)
$progress.Anchor = 'Top,Left,Right'
$progress.Minimum = 0; $progress.Maximum = 1000
$tabAuto.Controls.Add($progress)
$statusLabel = New-Label '영상을 추가한 뒤 [모자이크 시작]을 누르세요.' 16 498 934 26
$statusLabel.Anchor = 'Top,Left,Right'
$tabAuto.Controls.Add($statusLabel)
$logBox = New-Object System.Windows.Forms.TextBox
$logBox.SetBounds(16, 528, 934, 60)
$logBox.Anchor = 'Top,Bottom,Left,Right'
$logBox.Multiline = $true; $logBox.ReadOnly = $true
$logBox.ScrollBars = 'Vertical'; $logBox.Font = New-Object System.Drawing.Font('Malgun Gothic', 9)
$tabAuto.Controls.Add($logBox)

function Add-LogLine([string]$line) {
    if ($logBox.Text.Length -gt 20000) { $logBox.Text = $logBox.Text.Substring(10000) }
    $logBox.AppendText($line + [Environment]::NewLine)
}
$script:OutAuto = $true
function Add-Videos([string[]]$paths) {
    $added = 0
    foreach ($p in $paths) {
        if (!(Test-Path -LiteralPath $p -PathType Leaf)) { continue }
        if ([System.IO.Path]::GetExtension($p).ToLowerInvariant() -notin $script:VideoExts) { continue }
        if ($fileList.Items -notcontains $p) { [void]$fileList.Items.Add($p); $added++ }
    }
    if ($added -gt 0 -and $script:OutAuto -and $fileList.Items.Count -gt 0) {
        $firstDir = Split-Path ([string]$fileList.Items[0]) -Parent
        $outBox.Text = Join-Path $firstDir '_모자이크결과'
    }
    if ($added -gt 0) { $statusLabel.Text = "영상 $($fileList.Items.Count)개가 준비됐습니다. [모자이크 시작]을 누르세요." }
}
$btnAdd.Add_Click({
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Title = '모자이크할 영상 고르기 (여러 개 선택 가능)'
    $d.Filter = '동영상|*.mp4;*.mov;*.mkv;*.avi;*.m4v;*.wmv|모든 파일|*.*'
    $d.Multiselect = $true
    if ($d.ShowDialog() -eq 'OK') { Add-Videos $d.FileNames }
})
$btnRemove.Add_Click({
    while ($fileList.SelectedIndices.Count -gt 0) { $fileList.Items.RemoveAt($fileList.SelectedIndices[0]) }
})
$btnClear.Add_Click({ $fileList.Items.Clear() })
foreach ($target in @($fileList, $tabAuto)) {
    $target.AllowDrop = $true
    $target.Add_DragEnter({
        $e = $args[1]
        if ($e.Data.GetDataPresent([System.Windows.Forms.DataFormats]::FileDrop)) {
            $e.Effect = [System.Windows.Forms.DragDropEffects]::Copy
        } else { $e.Effect = [System.Windows.Forms.DragDropEffects]::None }
    })
    $target.Add_DragDrop({
        $e = $args[1]
        if ($e.Data.GetDataPresent([System.Windows.Forms.DataFormats]::FileDrop)) {
            Add-Videos ([string[]]$e.Data.GetData([System.Windows.Forms.DataFormats]::FileDrop))
        }
    })
}
$btnOut.Add_Click({
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = '결과 영상을 저장할 폴더를 고르세요'
    if ($d.ShowDialog() -eq 'OK') { $outBox.Text = $d.SelectedPath; $script:OutAuto = $false }
})
$outBox.Add_TextChanged({ if ($outBox.Focused) { $script:OutAuto = $false } })
$btnOpenOut.Add_Click({
    if ($outBox.Text -and (Test-Path $outBox.Text)) { Start-Process explorer.exe $outBox.Text }
})

# ---- auto processing state
$script:AutoQueue = @()
$script:AutoIndex = 0
$script:AutoResults = @()
$script:AutoOutDir = $null
function Set-AutoBusy([bool]$busy) {
    $btnStart.Enabled = !$busy
    $btnCancel.Enabled = $busy
    $btnAdd.Enabled = !$busy; $btnRemove.Enabled = !$busy; $btnClear.Enabled = !$busy
}
function Start-NextAutoFile {
    if ($script:AutoIndex -ge $script:AutoQueue.Count) {
        Set-AutoBusy $false
        $progress.Value = 1000
        $done = $script:AutoResults.Count
        $statusLabel.Text = "완료! 영상 $done개의 모자이크가 끝났습니다. 결과를 확인하고, 놓친 번호판이 있으면 [수동 보정으로 가기]를 누르세요."
        $btnOpenOut.Enabled = $true
        $btnGoManual.Enabled = ($done -gt 0)
        Add-LogLine '--- 모든 작업 완료 ---'
        return
    }
    $file = [string]$script:AutoQueue[$script:AutoIndex]
    $mode = if ($modeFast.Checked) { 'fast' } elseif ($modePrecise.Checked) { 'precise' } else { 'balanced' }
    $argList = @($script:Engine, $file, $script:AutoOutDir, '--mode', $mode, '--no-manual-prompt')
    if ($chkOverwrite.Checked) { $argList += '--overwrite' }
    if ($chkKeepRes.Checked) { $argList += '--keep-resolution' }
    $n = $script:AutoIndex + 1; $total = $script:AutoQueue.Count
    $statusLabel.Text = "[$n/$total] $([System.IO.Path]::GetFileName($file)) — 번호판을 찾는 중입니다..."
    Add-LogLine "[$n/$total] 시작: $file"
    $onLine = {
        param($line)
        Add-LogLine $line
        $frac = $null
        if ($line -match '탐지\s+(\d+)%') { $frac = 0.7 * ([int]$Matches[1] / 100.0) }
        elseif ($line -match '저장\s+(\d+)%') { $frac = 0.7 + 0.3 * ([int]$Matches[1] / 100.0) }
        if ($null -ne $frac) {
            $overall = ($script:AutoIndex + $frac) / [Math]::Max(1, $script:AutoQueue.Count)
            $progress.Value = [Math]::Min(1000, [int]($overall * 1000))
            $stage = if ($frac -lt 0.7) { '번호판을 찾는 중' } else { '모자이크 영상을 저장하는 중' }
            $statusLabel.Text = "[{0}/{1}] {2} — {3}... {4}%" -f ($script:AutoIndex + 1),
                $script:AutoQueue.Count, [System.IO.Path]::GetFileName([string]$script:AutoQueue[$script:AutoIndex]),
                $stage, [int]($overall * 100)
        }
    }
    $onDone = {
        param($code, $cancelled, $tag)
        $file = [string]$script:AutoQueue[$script:AutoIndex]
        $stem = [System.IO.Path]::GetFileNameWithoutExtension($file)
        $result = $null
        foreach ($suffix in @('', '_검토필요')) {
            $cand = Join-Path $script:AutoOutDir ($stem + $suffix + '.mp4')
            if (Test-Path $cand) { $result = $cand; break }
        }
        if ($cancelled) {
            Set-AutoBusy $false
            $statusLabel.Text = '작업을 취소했습니다. 이미 끝난 영상은 결과 폴더에 있습니다.'
            $btnOpenOut.Enabled = $true
            $btnGoManual.Enabled = ($script:AutoResults.Count -gt 0)
            return
        }
        if ($code -ne 0 -or !$result) {
            Add-LogLine "실패: $file (종료 코드 $code)"
            Show-Error '처리 실패' "이 영상을 처리하지 못했습니다:`r`n$file`r`n`r`n다른 영상은 계속 처리합니다."
        } else {
            $script:AutoResults += $result
            Add-LogLine "완료: $result"
        }
        $script:AutoIndex++
        Start-NextAutoFile
    }
    Start-JobProcess 'auto' $argList $onLine $onDone $null
}
$btnStart.Add_Click({
    if ($script:Job) { return }
    if ($fileList.Items.Count -eq 0) {
        Show-Error '영상이 없습니다' '먼저 [영상 추가]를 누르거나 영상 파일을 끌어다 놓으세요.'
        return
    }
    $outDir = $outBox.Text.Trim()
    if (!$outDir) {
        $firstDir = Split-Path ([string]$fileList.Items[0]) -Parent
        $outDir = Join-Path $firstDir '_모자이크결과'
        $outBox.Text = $outDir
    }
    try {
        if (!(Test-Path $outDir)) { New-Item -ItemType Directory -Path $outDir -Force | Out-Null }
    } catch {
        Show-Error '폴더 오류' "결과 폴더를 만들 수 없습니다:`r`n$outDir"
        return
    }
    $script:AutoQueue = @($fileList.Items | ForEach-Object { [string]$_ })
    $script:AutoIndex = 0
    $script:AutoResults = @()
    $script:AutoOutDir = $outDir
    $progress.Value = 0
    $btnOpenOut.Enabled = $false; $btnGoManual.Enabled = $false
    Set-AutoBusy $true
    Add-LogLine "=== 자동 모자이크 시작 (영상 $($script:AutoQueue.Count)개, 저장 폴더: $outDir) ==="
    Start-NextAutoFile
})
$btnCancel.Add_Click({
    $statusLabel.Text = '취소하는 중입니다...'
    Stop-JobProcess
})

# ================================================================ TAB 2: 수동
$tabManual = New-Object System.Windows.Forms.TabPage
$tabManual.Text = '2. 수동 보정 (놓친 번호판 가리기)'
$tabManual.Font = $font
$tabs.TabPages.Add($tabManual)

$mGuide = New-Label '순서: ① 결과 영상 열기 → ② 슬라이더로 놓친 번호판이 보이는 장면 찾기 → ③ 번호판을 마우스로 드래그 → ④ [이 구간 가리기 추가] → ⑤ [보정 영상 저장]' 16 10 900 24
$mGuide.Anchor = 'Top,Left,Right'
$tabManual.Controls.Add($mGuide)

$picture = New-Object System.Windows.Forms.PictureBox
$picture.SetBounds(16, 40, 640, 360)
$picture.Anchor = 'Top,Left'
$picture.BackColor = [System.Drawing.Color]::FromArgb(25, 25, 25)
$picture.SizeMode = 'Zoom'
$picture.AllowDrop = $true
$tabManual.Controls.Add($picture)

$btnOpenVideo = New-Button '결과 영상 열기' 672 40 260 44
$btnOpenVideo.Anchor = 'Top,Right'
$tabManual.Controls.Add($btnOpenVideo)
$mVideoLabel = New-Label '아직 영상을 열지 않았습니다.' 672 92 260 48
$mVideoLabel.Anchor = 'Top,Right'
$tabManual.Controls.Add($mVideoLabel)
$trackListLabel = New-Label '추가한 가리기 구간' 672 146 260 24
$trackListLabel.Anchor = 'Top,Right'
$tabManual.Controls.Add($trackListLabel)
$trackList = New-Object System.Windows.Forms.ListBox
$trackList.SetBounds(672, 172, 260, 150)
$trackList.Anchor = 'Top,Right'
$trackList.Font = $font
$tabManual.Controls.Add($trackList)
$btnDeleteTrack = New-Button '선택한 구간 삭제' 672 330 260 38
$btnDeleteTrack.Anchor = 'Top,Right'
$btnDeleteTrack.Enabled = $false
$tabManual.Controls.Add($btnDeleteTrack)

$btnPrev = New-Button '◀ 1초 뒤로' 16 408 110 38
$tabManual.Controls.Add($btnPrev)
$btnPlay = New-Button '▶ 재생' 132 408 110 38
$tabManual.Controls.Add($btnPlay)
$btnNext = New-Button '1초 앞으로 ▶' 248 408 120 38
$tabManual.Controls.Add($btnNext)
$frameLabel = New-Label '영상을 열어 주세요.' 380 414 552 26
$frameLabel.Anchor = 'Top,Left,Right'
$tabManual.Controls.Add($frameLabel)
$frameSlider = New-Object System.Windows.Forms.TrackBar
$frameSlider.SetBounds(16, 450, 916, 42)
$frameSlider.Anchor = 'Top,Left,Right'
$frameSlider.Minimum = 0; $frameSlider.Maximum = 100
$frameSlider.TickStyle = 'None'; $frameSlider.Enabled = $false
$tabManual.Controls.Add($frameSlider)

$btnSetStart = New-Button '여기부터 가리기 (시작 지정)' 16 500 230 42
$tabManual.Controls.Add($btnSetStart)
$btnSetEnd = New-Button '여기까지 가리기 (끝 지정)' 254 500 230 42
$tabManual.Controls.Add($btnSetEnd)
$rangeLabel = New-Label '구간을 지정하지 않으면: 지금 장면부터 영상 끝까지 가립니다.' 496 508 436 36
$rangeLabel.Anchor = 'Top,Left,Right'
$tabManual.Controls.Add($rangeLabel)

$btnAddTrack = New-Button '＋ 이 구간 가리기 추가' 16 552 300 52 $true
$tabManual.Controls.Add($btnAddTrack)
$btnSaveManual = New-Button '보정 영상 저장' 332 552 220 52
$tabManual.Controls.Add($btnSaveManual)
$mStatus = New-Label '' 568 560 364 44
$mStatus.Anchor = 'Top,Left,Right'
$tabManual.Controls.Add($mStatus)
$mNote = New-Label '※ 드래그한 박스는 번호판 움직임을 따라갑니다. 너무 빠르게 움직이거나 가려지면 따라가지 못할 수 있으니, 구간을 짧게 나눠 여러 번 추가하면 더 정확합니다.' 16 612 916 36
$mNote.Anchor = 'Top,Left,Right'
$tabManual.Controls.Add($mNote)
foreach ($b in @($btnPrev, $btnPlay, $btnNext, $btnSetStart, $btnSetEnd, $btnAddTrack, $btnSaveManual)) {
    $b.Enabled = $false
}

$script:MVideo = $null; $script:MInfo = $null; $script:MFrame = 0
$script:MStart = $null; $script:MEnd = $null; $script:MSelection = $null
$script:MDragging = $false; $script:MDragStart = $null; $script:MPlaying = $false
$script:MTracksPath = Join-Path $env:TEMP ("plate_pro_manual_" + [guid]::NewGuid().ToString('N') + '.json')
$script:MPreviewPath = Join-Path $env:TEMP ("plate_pro_preview_" + [guid]::NewGuid().ToString('N') + '.jpg')
'{"tracks":[]}' | Set-Content -LiteralPath $script:MTracksPath -Encoding UTF8

function Format-Time([double]$sec) {
    $m = [int][Math]::Floor($sec / 60); $s = $sec - $m * 60
    return ('{0}:{1:00.0}' -f $m, $s)
}
function Display-Rect {
    if (!$picture.Image) { return $null }
    $s = [Math]::Min($picture.ClientSize.Width / $picture.Image.Width,
                     $picture.ClientSize.Height / $picture.Image.Height)
    return @{ S = $s
              X = ($picture.ClientSize.Width - $picture.Image.Width * $s) / 2
              Y = ($picture.ClientSize.Height - $picture.Image.Height * $s) / 2 }
}
function Video-Point($pt) {
    $r = Display-Rect; if (!$r) { return $null }
    $x = [Math]::Max(0, [Math]::Min([double]$script:MInfo.width, ($pt.X - $r.X) / $r.S))
    $y = [Math]::Max(0, [Math]::Min([double]$script:MInfo.height, ($pt.Y - $r.Y) / $r.S))
    return , @([int][Math]::Round($x), [int][Math]::Round($y))
}
$script:MShowing = $false
function Show-Frame([int]$n) {
    if (!$script:MVideo -or $script:MShowing) { return }
    $script:MShowing = $true
    try {
        $n = [Math]::Max(0, [Math]::Min([int]$script:MInfo.frames - 1, $n))
        $script:MFrame = $n
        $null = Invoke-BackendSync @('frame', $script:MVideo, "$n", $script:MPreviewPath, '--tracks', $script:MTracksPath)
        if ($picture.Image) { $picture.Image.Dispose() }
        $im = [System.Drawing.Image]::FromFile($script:MPreviewPath)
        $picture.Image = New-Object System.Drawing.Bitmap($im)
        $im.Dispose()
        $frameLabel.Text = "지금 장면: $(Format-Time ($n / $script:MInfo.fps)) / 전체 $(Format-Time $script:MInfo.duration)"
        if ($frameSlider.Value -ne $n) { $frameSlider.Value = $n }
        $picture.Invalidate()
    } catch {
        Show-Error '미리보기 오류' $_.Exception.Message
        Stop-Play
    } finally { $script:MShowing = $false }
}
function Refresh-TrackList {
    $trackList.Items.Clear()
    try {
        $d = Get-Content -Raw -LiteralPath $script:MTracksPath -Encoding UTF8 | ConvertFrom-Json
        $i = 1
        foreach ($t in @($d.tracks)) {
            $fps = if ($script:MInfo) { $script:MInfo.fps } else { 30 }
            [void]$trackList.Items.Add(("{0}번 구간: {1} ~ {2}" -f $i,
                (Format-Time ($t.start / $fps)), (Format-Time ($t.end / $fps))))
            $i++
        }
    } catch { }
    $btnDeleteTrack.Enabled = ($trackList.Items.Count -gt 0)
    $btnSaveManual.Enabled = ($trackList.Items.Count -gt 0 -and $null -ne $script:MVideo)
}
function Open-ManualVideo([string]$path) {
    try {
        if ([string]::IsNullOrWhiteSpace($path) -or !(Test-Path -LiteralPath $path -PathType Leaf)) { return }
        if ([System.IO.Path]::GetExtension($path).ToLowerInvariant() -notin $script:VideoExts) {
            throw 'MP4, MOV, MKV, AVI, M4V, WMV 영상 파일을 선택해 주세요.'
        }
        Stop-Play
        $script:MVideo = $path
        $script:MInfo = (Invoke-BackendSync @('probe', $path) | Select-Object -Last 1) | ConvertFrom-Json
        $script:MStart = $null; $script:MEnd = $null; $script:MSelection = $null
        '{"tracks":[]}' | Set-Content -LiteralPath $script:MTracksPath -Encoding UTF8
        $frameSlider.Maximum = [Math]::Max(1, [int]$script:MInfo.frames - 1)
        $frameSlider.Value = 0; $frameSlider.Enabled = $true
        foreach ($b in @($btnPrev, $btnPlay, $btnNext, $btnSetStart, $btnSetEnd, $btnAddTrack)) { $b.Enabled = $true }
        $mVideoLabel.Text = "$([System.IO.Path]::GetFileName($path))`r`n길이 $(Format-Time $script:MInfo.duration)"
        $rangeLabel.Text = '구간을 지정하지 않으면: 지금 장면부터 영상 끝까지 가립니다.'
        $mStatus.Text = '놓친 번호판이 보이는 장면을 찾은 뒤, 번호판을 마우스로 드래그하세요.'
        Refresh-TrackList
        Show-Frame 0
    } catch { Show-Error '영상 열기 오류' $_.Exception.Message }
}
$btnOpenVideo.Add_Click({
    $d = New-Object System.Windows.Forms.OpenFileDialog
    $d.Title = '자동 모자이크가 적용된 결과 영상 고르기'
    $d.Filter = '동영상|*.mp4;*.mov;*.mkv;*.avi;*.m4v;*.wmv|모든 파일|*.*'
    if ($script:AutoOutDir -and (Test-Path $script:AutoOutDir)) { $d.InitialDirectory = $script:AutoOutDir }
    if ($d.ShowDialog() -eq 'OK') { Open-ManualVideo $d.FileName }
})
foreach ($target in @($picture, $tabManual)) {
    $target.AllowDrop = $true
    $target.Add_DragEnter({
        $e = $args[1]
        if ($e.Data.GetDataPresent([System.Windows.Forms.DataFormats]::FileDrop)) {
            $e.Effect = [System.Windows.Forms.DragDropEffects]::Copy
        } else { $e.Effect = [System.Windows.Forms.DragDropEffects]::None }
    })
    $target.Add_DragDrop({
        $e = $args[1]
        if ($e.Data.GetDataPresent([System.Windows.Forms.DataFormats]::FileDrop)) {
            $files = $e.Data.GetData([System.Windows.Forms.DataFormats]::FileDrop)
            if ($files.Count -gt 0) { Open-ManualVideo $files[0] }
        }
    })
}
$btnGoManual.Add_Click({
    $tabs.SelectedTab = $tabManual
    if ($script:AutoResults.Count -gt 0) { Open-ManualVideo ([string]$script:AutoResults[0]) }
})

# ---- playback (frame stepping preview; may be choppy on slow PCs)
$script:PlayTimer = New-Object System.Windows.Forms.Timer
$script:PlayTimer.Interval = 400
$script:PlayTimer.Add_Tick({
    if (!$script:MVideo) { Stop-Play; return }
    $step = [Math]::Max(1, [int]($script:MInfo.fps * 0.4))
    $nextFrame = $script:MFrame + $step
    if ($nextFrame -ge [int]$script:MInfo.frames - 1) { Show-Frame ([int]$script:MInfo.frames - 1); Stop-Play; return }
    Show-Frame $nextFrame
})
function Stop-Play {
    $script:MPlaying = $false
    $script:PlayTimer.Stop()
    $btnPlay.Text = '▶ 재생'
}
$btnPlay.Add_Click({
    if ($script:MPlaying) { Stop-Play }
    else {
        $script:MPlaying = $true
        $btnPlay.Text = '⏸ 일시정지'
        $script:PlayTimer.Start()
    }
})
$btnPrev.Add_Click({ Stop-Play; Show-Frame ($script:MFrame - [int]$script:MInfo.fps) })
$btnNext.Add_Click({ Stop-Play; Show-Frame ($script:MFrame + [int]$script:MInfo.fps) })
$script:SliderTimer = New-Object System.Windows.Forms.Timer
$script:SliderTimer.Interval = 250
$script:SliderTimer.Add_Tick({ $script:SliderTimer.Stop(); Show-Frame $frameSlider.Value })
$frameSlider.Add_Scroll({ Stop-Play; $script:SliderTimer.Stop(); $script:SliderTimer.Start() })

function Update-RangeLabel {
    $fps = $script:MInfo.fps
    $s = if ($null -ne $script:MStart) { Format-Time ($script:MStart / $fps) } else { '지금 장면' }
    $e = if ($null -ne $script:MEnd) { Format-Time ($script:MEnd / $fps) } else { '영상 끝' }
    $rangeLabel.Text = "가릴 구간: $s ~ $e"
}
$btnSetStart.Add_Click({ $script:MStart = $script:MFrame; Update-RangeLabel })
$btnSetEnd.Add_Click({ $script:MEnd = $script:MFrame; Update-RangeLabel })

$picture.Add_MouseDown({
    $e = $args[1]
    if (!$script:MVideo -or !$picture.Image -or $e.Button -ne [System.Windows.Forms.MouseButtons]::Left) { return }
    Stop-Play
    $p = Video-Point $e.Location; if ($null -eq $p) { return }
    $script:MDragging = $true; $script:MDragStart = $p
    $script:MSelection = @($p[0], $p[1], $p[0], $p[1])
    $picture.Invalidate()
})
$picture.Add_MouseMove({
    if ($script:MDragging) {
        $p = Video-Point $args[1].Location
        if ($null -ne $p) {
            $script:MSelection = @([Math]::Min($script:MDragStart[0], $p[0]),
                [Math]::Min($script:MDragStart[1], $p[1]),
                [Math]::Max($script:MDragStart[0], $p[0]),
                [Math]::Max($script:MDragStart[1], $p[1]))
            $picture.Invalidate()
        }
    }
})
$picture.Add_MouseUp({
    if ($script:MDragging) {
        $script:MDragging = $false
        $p = Video-Point $args[1].Location
        if ($null -ne $p) {
            $script:MSelection = @([Math]::Min($script:MDragStart[0], $p[0]),
                [Math]::Min($script:MDragStart[1], $p[1]),
                [Math]::Max($script:MDragStart[0], $p[0]),
                [Math]::Max($script:MDragStart[1], $p[1]))
        }
        $picture.Invalidate()
        if ($script:MSelection -and ($script:MSelection[2] - $script:MSelection[0]) -ge 4) {
            $mStatus.Text = '박스를 그렸습니다. 구간을 확인하고 [이 구간 가리기 추가]를 누르세요.'
        }
    }
})
$picture.Add_Paint({
    if ($script:MSelection -and $picture.Image) {
        $r = Display-Rect
        if ($r) {
            $x = $r.X + $script:MSelection[0] * $r.S; $y = $r.Y + $script:MSelection[1] * $r.S
            $w = ($script:MSelection[2] - $script:MSelection[0]) * $r.S
            $h = ($script:MSelection[3] - $script:MSelection[1]) * $r.S
            $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::Yellow, 3)
            $args[1].Graphics.DrawRectangle($pen, [single]$x, [single]$y, [single]$w, [single]$h)
            $pen.Dispose()
        }
    }
})

$btnAddTrack.Add_Click({
    if ($script:Job) { return }
    try {
        if (!$script:MSelection -or ($script:MSelection[2] - $script:MSelection[0]) -lt 4 -or
            ($script:MSelection[3] - $script:MSelection[1]) -lt 4) {
            throw '먼저 미리보기 화면에서 번호판을 마우스로 드래그해 박스를 그려주세요.'
        }
        $s = if ($null -ne $script:MStart) { [int]$script:MStart } else { [int]$script:MFrame }
        $e = if ($null -ne $script:MEnd) { [int]$script:MEnd } else { [int]$script:MInfo.frames - 1 }
        if ($e -lt $s) { throw '끝 구간이 시작 구간보다 앞에 있습니다. 구간을 다시 지정해 주세요.' }
        Stop-Play
        if ($script:MFrame -ne $s) {
            $mStatus.Text = '시작 장면으로 이동하는 중입니다...'
            [System.Windows.Forms.Application]::DoEvents()
            Show-Frame $s
        }
        $btnAddTrack.Enabled = $false; $btnSaveManual.Enabled = $false
        $mStatus.Text = '번호판 움직임을 따라가는 중입니다. 잠시 기다려 주세요...'
        $b = $script:MSelection
        $argList = @($script:Backend, 'track', $script:MVideo, "$s", "$e",
                     [string]$b[0], [string]$b[1], [string]$b[2], [string]$b[3], $script:MTracksPath)
        $onLine = { param($line) if ($line -match '추적 중') { $mStatus.Text = $line } }
        $onDone = {
            param($code, $cancelled, $tag)
            $btnAddTrack.Enabled = $true
            if ($code -eq 0) {
                $script:MSelection = $null
                $mStatus.Text = '구간을 추가했습니다. 다른 놓친 번호판도 같은 방법으로 추가할 수 있습니다.'
                Refresh-TrackList
                Show-Frame $script:MFrame
            } else {
                Show-Error '가리기 추가 실패' '번호판을 따라가는 데 실패했습니다. 구간을 짧게 나눠 다시 시도해 보세요.'
                Refresh-TrackList
            }
        }
        Start-JobProcess 'track' $argList $onLine $onDone $null
    } catch { Show-Error '입력 확인' $_.Exception.Message }
})
$btnDeleteTrack.Add_Click({
    try {
        $idx = $trackList.SelectedIndex
        if ($idx -lt 0) { throw '삭제할 구간을 목록에서 먼저 선택해 주세요.' }
        $d = Get-Content -Raw -LiteralPath $script:MTracksPath -Encoding UTF8 | ConvertFrom-Json
        $l = @($d.tracks)
        $kept = @()
        for ($i = 0; $i -lt $l.Count; $i++) { if ($i -ne $idx) { $kept += $l[$i] } }
        $l = $kept
        @{ tracks = $l } | ConvertTo-Json -Depth 100 |
            Set-Content -LiteralPath $script:MTracksPath -Encoding UTF8
        Refresh-TrackList
        Show-Frame $script:MFrame
        $mStatus.Text = '선택한 구간을 삭제했습니다.'
    } catch { Show-Error '삭제 오류' $_.Exception.Message }
})
$btnSaveManual.Add_Click({
    if ($script:Job) { return }
    try {
        $d = New-Object System.Windows.Forms.SaveFileDialog
        $d.Title = '보정 영상 저장'
        $d.Filter = 'MP4 동영상|*.mp4'
        $d.FileName = [System.IO.Path]::GetFileNameWithoutExtension($script:MVideo) + '_수동보정.mp4'
        $d.InitialDirectory = Split-Path $script:MVideo -Parent
        if ($d.ShowDialog() -ne 'OK') { return }
        if ([System.IO.Path]::GetFullPath($d.FileName) -eq [System.IO.Path]::GetFullPath($script:MVideo)) {
            throw '원본 영상과 다른 이름으로 저장해 주세요.'
        }
        $btnSaveManual.Enabled = $false; $btnAddTrack.Enabled = $false
        $mStatus.Text = '보정 영상을 저장하는 중입니다...'
        $outFile = $d.FileName
        $argList = @($script:Backend, 'render', $script:MVideo, $outFile, $script:MTracksPath)
        $onLine = { param($line) if ($line -match '저장 중') { $mStatus.Text = "보정 영상 $line" } }
        $onDone = {
            param($code, $cancelled, $tag)
            $btnAddTrack.Enabled = $true
            Refresh-TrackList
            if ($code -eq 0 -and (Test-Path $tag)) {
                $mStatus.Text = "저장 완료: $tag"
                $answer = [System.Windows.Forms.MessageBox]::Show(
                    "보정 영상을 저장했습니다.`r`n$tag`r`n`r`n저장된 폴더를 열까요?", '완료',
                    [System.Windows.Forms.MessageBoxButtons]::YesNo,
                    [System.Windows.Forms.MessageBoxIcon]::Information)
                if ($answer -eq 'Yes') { Start-Process explorer.exe (Split-Path $tag -Parent) }
            } else {
                Show-Error '저장 실패' '보정 영상을 저장하지 못했습니다. 저장 폴더에 쓸 수 있는지 확인해 주세요.'
            }
        }
        Start-JobProcess 'render' $argList $onLine $onDone $outFile
    } catch { Show-Error '저장 오류' $_.Exception.Message }
})

$form.Add_FormClosing({
    if ($script:Job) {
        $answer = [System.Windows.Forms.MessageBox]::Show(
            '작업이 진행 중입니다. 정말 종료할까요?', '종료 확인',
            [System.Windows.Forms.MessageBoxButtons]::YesNo,
            [System.Windows.Forms.MessageBoxIcon]::Question)
        if ($answer -ne 'Yes') { $args[1].Cancel = $true; return }
        Stop-JobProcess
    }
})
$form.Add_FormClosed({
    if ($picture.Image) { $picture.Image.Dispose() }
    Remove-Item $script:MPreviewPath -Force -ErrorAction SilentlyContinue
    Remove-Item $script:MTracksPath -Force -ErrorAction SilentlyContinue
})
Write-Log 'GUI 시작'
[void]$form.ShowDialog()
