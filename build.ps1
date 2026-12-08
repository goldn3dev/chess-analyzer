# Builds "Chess Analyzer\ChessAnalyzer.exe" with the engine folder beside it.
Set-Location $PSScriptRoot
$work = Join-Path $env:TEMP "chess-analyzer-build"
New-Item -ItemType Directory -Force $work | Out-Null

# App icon: a white knight on a green rounded square, stored as a PNG inside an .ico
Add-Type -AssemblyName System.Drawing
$bitmap = New-Object Drawing.Bitmap 256, 256
$g = [Drawing.Graphics]::FromImage($bitmap)
$g.SmoothingMode = "AntiAlias"
$g.TextRenderingHint = "AntiAliasGridFit"
$shape = New-Object Drawing.Drawing2D.GraphicsPath
foreach ($c in @(@(0, 0, 180), @(160, 0, 270), @(160, 160, 0), @(0, 160, 90))) {
    $shape.AddArc($c[0], $c[1], 96, 96, $c[2], 90)
}
$shape.CloseFigure()
$g.FillPath((New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(129, 182, 76))), $shape)
$center = New-Object Drawing.StringFormat
$center.Alignment = "Center"; $center.LineAlignment = "Center"
$font = New-Object Drawing.Font "Segoe UI Symbol", 180, ([Drawing.FontStyle]::Regular), ([Drawing.GraphicsUnit]::Pixel)
$g.DrawString([string][char]0x265E, $font, [Drawing.Brushes]::White, (New-Object Drawing.RectangleF 0, 4, 256, 256), $center)
$png = New-Object IO.MemoryStream
$bitmap.Save($png, [Drawing.Imaging.ImageFormat]::Png)
$ico = New-Object IO.MemoryStream
$writer = New-Object IO.BinaryWriter $ico
$writer.Write([byte[]](0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 1, 0, 32, 0))
$writer.Write([int]$png.Length)
$writer.Write([int]22)
$writer.Write($png.ToArray())
[IO.File]::WriteAllBytes("$work\icon.ico", $ico.ToArray())

python -m PyInstaller --noconfirm --onefile --windowed --log-level WARN --name ChessAnalyzer `
    --icon "$work\icon.ico" --add-data "$PSScriptRoot\ui.html;." --add-data "$PSScriptRoot\openings.tsv;." `
    --distpath "$PSScriptRoot\Chess Analyzer" --workpath $work --specpath $work chess_analyzer.pyw
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Copy-Item engine "Chess Analyzer" -Recurse -Force
