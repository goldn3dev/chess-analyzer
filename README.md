# Chess Analyzer

Desktop game review for Windows, powered by Stockfish: move ratings and commentary,
accuracy and a letter grade, best-move playback, position analysis and bot matches.
It is for studying finished games. Don't use an engine during a game against another person.

## Install

Download `ChessAnalyzer.zip` from the [latest release](https://github.com/goldn3dev/chess-analyzer/releases/latest),
unzip it and run `ChessAnalyzer.exe`. Keep the `engine` folder next to it.
The app checks for a newer release on launch (or press **Check for updates**) and updates itself
when you click **Update now**.

## Your games

Under **My Games**, enter a chess.com username to list the latest games and click one to review it.
This uses chess.com's public API, so no password is needed. The list refreshes when you come back
to the app after 30 seconds or more away, or when you press **Refresh**.

## Looks

Pick board colours under **Play & Edit**. To use your own artwork, press **Open texture pack folder**
and add a folder with images named `wP`...`wK` and `bP`...`bK` (plus optional `board` and rating icons).
Only use artwork you have the right to use, and don't commit other people's art here.

## Build from source

```powershell
pip install -r requirements.txt
```

Put [Stockfish](https://stockfishchess.org/download/) in an `engine` folder, then:

```powershell
python chess_analyzer.pyw
```

`python chess_analyzer.pyw --check` runs the tests, `build.ps1` makes the exe and
`release.ps1` publishes it (raise `VERSION` in `chess_analyzer.pyw` first).

## License

Opening names come from [lichess-org/chess-openings](https://github.com/lichess-org/chess-openings)
(`openings.tsv`, CC0).

GPL-3.0 (see `LICENSE`). Uses [python-chess](https://github.com/niklasf/python-chess) (GPL-3.0)
and bundles [Stockfish](https://github.com/official-stockfish/Stockfish) (GPL-3.0) in releases.
