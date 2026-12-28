# Windows PowerShell 5.1, -NoProfile -STA -File. The caller starts this child
# only after explicit camera enablement. Stdout contains JPEG bytes only.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'
$status = 1
$capture = $reader = $control = $outputStream = $null
$started = $false

function Confirm-CameraRequested {
    while ($script:command.IsCompleted) {
        $line = $script:command.GetAwaiter().GetResult()
        if ($null -eq $line -or $line -eq 'stop') {
            throw [OperationCanceledException]::new()
        }
        $script:command = $script:control.ReadLineAsync()
    }
}

function Wait-CameraTask([Threading.Tasks.Task]$Task, [int]$Milliseconds) {
    $deadline = $script:clock.ElapsedMilliseconds + $Milliseconds
    while (!$Task.IsCompleted) {
        Confirm-CameraRequested
        if ($script:clock.ElapsedMilliseconds -ge $deadline) {
            throw [TimeoutException]::new()
        }
        [Windows.Forms.Application]::DoEvents()
        [void]$Task.Wait(8)
    }
}

function Wait-CameraOperation($Operation, [Type]$ResultType = $null) {
    $method = $script:actionMethod
    if ($ResultType) {
        $method = $script:resultMethod.MakeGenericMethod([Type[]]@($ResultType))
    }
    $task = $method.Invoke($null, [object[]]@($Operation))
    try {
        Wait-CameraTask $task 10000
        if ($ResultType) { return ,($task.GetAwaiter().GetResult()) }
        [void]$task.GetAwaiter().GetResult()
    } finally {
        if (!$task.IsCompleted) {
            try { $Operation.Cancel() } catch {}
        }
    }
}

function Close-CameraObject($Object) {
    if ($null -ne $Object) {
        try { ([IDisposable]$Object).Dispose() } catch {}
    }
}

function Convert-CameraFrame($Bitmap) {
    # Preserve aspect ratio. A high-detail frame gets one smaller retry.
    foreach ($width in 320, 224) {
        Confirm-CameraRequested
        $stream = $script:memoryType::new()
        $inputStream = $null
        try {
            $operation = $script:encoderType::CreateAsync($script:encoderType::JpegEncoderId, $stream)
            $encoder = Wait-CameraOperation $operation $script:encoderType
            $encoder.SetSoftwareBitmap($Bitmap)
            $scale = [Math]::Min(1.0, [Math]::Min($width / $Bitmap.PixelWidth,
                                                 (0.75 * $width) / $Bitmap.PixelHeight))
            $encoder.BitmapTransform.ScaledWidth = [uint32][Math]::Max(1.0, [Math]::Floor($Bitmap.PixelWidth * $scale))
            $encoder.BitmapTransform.ScaledHeight = [uint32][Math]::Max(1.0, [Math]::Floor($Bitmap.PixelHeight * $scale))
            Wait-CameraOperation ($encoder.FlushAsync())
            if ($stream.Size -gt 65536) { continue }
            if ($stream.Size -lt 4) { throw 'No JPEG' }
            $bytes = [byte[]]::new([int]$stream.Size)
            $inputStream = [IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream.GetInputStreamAt(0))
            $offset = 0
            while ($offset -lt $bytes.Length) {
                $read = $inputStream.ReadAsync($bytes, $offset, $bytes.Length - $offset)
                Wait-CameraTask $read 1000
                $count = $read.GetAwaiter().GetResult()
                if (!$count) { throw 'Incomplete JPEG' }
                $offset += $count
            }
            if ($bytes[0] -ne 255 -or $bytes[1] -ne 216 -or
                $bytes[-2] -ne 255 -or $bytes[-1] -ne 217) { throw 'Invalid JPEG' }
            return ,$bytes
        } finally {
            Close-CameraObject $inputStream
            Close-CameraObject $stream
        }
    }
}

try {
    if (![Console]::IsInputRedirected -or ![Console]::IsOutputRedirected -or
        [Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') { throw 'Pipes and STA required' }
    # Console.In is synchronized and can block inside ReadLineAsync.
    $control = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.Encoding]::ASCII)
    $command = $control.ReadLineAsync()
    $outputStream = [Console]::OpenStandardOutput()
    $clock = [Diagnostics.Stopwatch]::StartNew()
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    Add-Type -AssemblyName System.Windows.Forms
    $methods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Length -eq 1
    }
    $actionMethod = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' }
    $resultMethod = $methods | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }
    $groupType = [Windows.Media.Capture.Frames.MediaFrameSourceGroup,Windows.Media.Capture,ContentType=WindowsRuntime]
    $listType = [Collections.Generic.IReadOnlyList[int]].GetGenericTypeDefinition().MakeGenericType([Type[]]@($groupType))
    $readerType = [Windows.Media.Capture.Frames.MediaFrameReader,Windows.Media.Capture,ContentType=WindowsRuntime]
    $startType = [Windows.Media.Capture.Frames.MediaFrameReaderStartStatus,Windows.Media.Capture,ContentType=WindowsRuntime]
    $encoderType = [Windows.Graphics.Imaging.BitmapEncoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
    $memoryType = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
    $subtype = [Windows.Media.MediaProperties.MediaEncodingSubtypes,Windows.Media.MediaProperties,ContentType=WindowsRuntime]::Bgra8
    Confirm-CameraRequested
    $groups = Wait-CameraOperation ($groupType::FindAllAsync()) $listType
    $sourceId = $null
    :selection foreach ($group in $groups) {
        foreach ($kind in 'VideoPreview', 'VideoRecord') {
            foreach ($info in $group.SourceInfos) {
                if ($info.SourceKind -eq 'Color' -and $info.MediaStreamType -eq $kind) {
                    $sourceId = $info.Id
                    $selected = $group
                    break selection
                }
            }
        }
    }
    if (!$sourceId) { throw 'No color camera' }
    $settings = [Windows.Media.Capture.MediaCaptureInitializationSettings,Windows.Media.Capture,ContentType=WindowsRuntime]::new()
    $settings.SourceGroup = $selected
    $settings.StreamingCaptureMode = 'Video'
    $settings.MemoryPreference = 'Cpu'
    $settings.SharingMode = 'SharedReadOnly'
    Confirm-CameraRequested
    $capture = [Windows.Media.Capture.MediaCapture,Windows.Media.Capture,ContentType=WindowsRuntime]::new()
    Wait-CameraOperation ($capture.InitializeAsync($settings))
    $source = $capture.FrameSources[$sourceId]
    $reader = Wait-CameraOperation ($capture.CreateFrameReaderAsync($source, $subtype)) $readerType
    $reader.AcquisitionMode = 'Realtime'
    $result = Wait-CameraOperation ($reader.StartAsync()) $startType
    if ($result -ne 'Success') { throw 'Camera unavailable' }
    $started = $true
    $next = $last = $clock.ElapsedMilliseconds
    while ($true) {
        Confirm-CameraRequested
        [Windows.Forms.Application]::DoEvents()
        $now = $clock.ElapsedMilliseconds
        if ($now - $last -gt 5000) { throw 'Camera stopped' }
        if ($now -lt $next) { [Threading.Thread]::Sleep(8); continue }
        $frame = $reader.TryAcquireLatestFrame()
        if ($null -eq $frame) { [Threading.Thread]::Sleep(8); continue }
        $next = $now + 105
        $bitmap = $null
        try {
            $bitmap = $frame.VideoMediaFrame.SoftwareBitmap
            if (!$bitmap) { throw 'No CPU video frame' }
            $jpeg = Convert-CameraFrame $bitmap
        } finally {
            Close-CameraObject $bitmap
            Close-CameraObject $frame
        }
        if (!$jpeg) { continue }
        Confirm-CameraRequested
        $write = $outputStream.WriteAsync($jpeg, 0, $jpeg.Length)
        Wait-CameraTask $write 1500
        [void]$write.GetAwaiter().GetResult()
        $last = $clock.ElapsedMilliseconds
    }
} catch [OperationCanceledException] {
    $status = 0
} catch {
    $status = 1
} finally {
    if ($started) {
        try {
            $stop = $actionMethod.Invoke($null, [object[]]@($reader.StopAsync()))
            [void]$stop.Wait(350)
        } catch {}
    }
    Close-CameraObject $reader
    Close-CameraObject $capture
    Close-CameraObject $outputStream
    Close-CameraObject $control
}
exit $status
