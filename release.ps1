# Publishes the current VERSION as a GitHub release; installed copies then offer the update.
Set-Location $PSScriptRoot
$version = (Select-String chess_analyzer.pyw -Pattern '^VERSION = "([\d.]+)"').Matches.Groups[1].Value
if (-not $version) { throw "VERSION not found" }

powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
if ($LASTEXITCODE) { throw "build failed" }
$check = Start-Process ".\Chess Analyzer\ChessAnalyzer.exe" -ArgumentList "--check" -PassThru
$null = $check.Handle
if (-not $check.WaitForExit(180000) -or $check.ExitCode) { throw "the built exe failed its self-check" }

Remove-Item ChessAnalyzer.zip -ErrorAction SilentlyContinue
# Only the program and engine: never your own texture packs or settings.
Compress-Archive -Path "Chess Analyzer\ChessAnalyzer.exe", "Chess Analyzer\engine" -DestinationPath ChessAnalyzer.zip
gh release create "v$version" "Chess Analyzer\ChessAnalyzer.exe" ChessAnalyzer.zip `
    --title "Chess Analyzer $version" `
    --notes "New here? Download ChessAnalyzer.zip, unzip it and run ChessAnalyzer.exe. The separate ChessAnalyzer.exe download is used by the auto-updater; you don't need it."
