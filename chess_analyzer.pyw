"""Chess analyzer and game review on top of Stockfish. The interface is ui.html."""
import base64
import ctypes
import functools
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import namedtuple
from pathlib import Path

import chess
import chess.engine
import chess.pgn
import chess.svg
import webview

VERSION = "1.0.5"  # raise this, then run release.ps1 to publish an update
REPO = "goldn3dev/chess-analyzer"
LATEST_RELEASE = f"https://api.github.com/repos/{REPO}/releases/latest"
# chess.com's official read-only API; it needs no password.
CHESSCOM = "https://api.chess.com/pub/player/"
THINK_SECONDS = 1.0
REVIEW_SECONDS = 0.4  # per position, so an 80-ply game takes about half a minute
BOT_SECONDS = 0.1
EXPLAIN_SECONDS, THREAT_SECONDS = 1.0, 0.4
# Bot strength choices (approximate Elo); None is full strength. 1320 is Stockfish's floor.
STRENGTHS = {"Full": None, "2500": 2500, "2000": 2000, "1600": 1600, "1320": 1320}

RATINGS = {  # name: (icon, colour), in report order
    "Brilliant": ("!!", "#1baca6"), "Great": ("!", "#5c8bb0"), "Best": ("★", "#81b64c"),
    "Excellent": ("✔", "#96bc4b"), "Good": ("✓", "#95b08a"), "Inaccuracy": ("?!", "#e6b022"),
    "Mistake": ("?", "#ff9f43"), "Miss": ("✕", "#ff7769"), "Blunder": ("??", "#fa412d"),
}
BAD = ("Mistake", "Miss", "Blunder")
GRADES = [letter + sign for letter in "FDCBAS" for sign in ("-", "", "+")]
# Rough accuracy a player of each rating usually reaches (our own estimate, not chess.com's).
EXPECTED = ((100, 55), (400, 62), (800, 69), (1200, 75), (1600, 81), (2000, 86),
            (2400, 91), (2800, 94), (3500, 97))
VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5,
          chess.QUEEN: 9, chess.KING: 100}

# chance = White's winning chance 0..1; second = the same after the second-best move.
Result = namedtuple("Result", "chance best second text short line")


def version_number(tag):
    found = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    return tuple(map(int, found.groups())) if found else None


def find_update(release, current=VERSION):
    """Pick the newer exe out of GitHub's description of the latest release, or None."""
    newest = version_number(release.get("tag_name", ""))
    if not newest or newest <= version_number(current):
        return None
    for asset in release.get("assets", []):
        url, digest = asset.get("browser_download_url", ""), asset.get("digest") or ""
        # Only run a file from our own releases whose checksum GitHub tells us.
        if (asset.get("name") == "ChessAnalyzer.exe" and digest.startswith("sha256:")
                and url.startswith(f"https://github.com/{REPO}/releases/download/")):
            return {"version": release["tag_name"].lstrip("v"), "url": url, "sha256": digest[7:]}
    return None


def download(url, timeout):
    request = urllib.request.Request(url, headers={"User-Agent": "ChessAnalyzer"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def install(data, sha256, exe):
    """Replace the exe. Windows lets a running program be renamed, but not overwritten."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("the download is damaged (checksum mismatch)")
    new, old = exe.with_suffix(".new"), exe.with_suffix(".old")
    new.write_bytes(data)
    old.unlink(missing_ok=True)
    exe.rename(old)
    try:
        new.rename(exe)
    except OSError:
        old.rename(exe)
        raise


def remove_leftover(exe):
    """Delete the previous version, waiting while it is still closing."""
    for _ in range(40):
        try:
            return exe.with_suffix(".old").unlink(missing_ok=True)
        except OSError:
            time.sleep(0.5)  # if it never frees up, the next launch gets it


def app_folder():
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent


IMAGE_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp",
               ".jpg": "image/jpeg"}


def list_packs(folder):
    return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []


def load_pack(folder, name):
    """Images from packs/<name>/ as data URLs; anything missing keeps the built-in look."""
    pack = {"pieces": {}, "ratings": {}, "board": None}
    if name not in list_packs(folder):  # also keeps the page from naming other folders
        return pack

    def image(stem):
        for extension, kind in IMAGE_TYPES.items():
            file = folder / name / (stem + extension)
            if file.is_file() and file.stat().st_size <= 4_000_000:
                return f"data:{kind};base64,{base64.b64encode(file.read_bytes()).decode()}"

    for symbol in "PNBRQKpnbrqk":  # wP.png, bK.svg and so on
        found = image(("w" if symbol.isupper() else "b") + symbol.upper())
        if found:
            pack["pieces"][symbol] = found
    for rating in RATINGS:
        found = image(rating.lower())
        if found:
            pack["ratings"][rating] = found
    pack["board"] = image("board")
    return pack


def recent_games(username, fetch=download, limit=30):
    """The player's latest standard games from chess.com, newest first."""
    name = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,50}", name):
        raise ValueError("That isn't a valid chess.com username.")
    months = json.loads(fetch(f"{CHESSCOM}{name}/games/archives", 15))["archives"]
    games = []
    for month in reversed(months[-6:]):
        if not month.startswith(CHESSCOM):
            continue
        for game in reversed(json.loads(fetch(month, 20))["games"]):
            if game.get("rules") != "chess" or not game.get("pgn"):
                continue
            color = "white" if game["white"]["username"].lower() == name else "black"
            me, them = game[color], game["black" if color == "white" else "white"]
            games.append({
                "color": color, "opponent": them["username"], "opponentRating": them.get("rating"),
                "rating": me.get("rating"), "kind": game.get("time_class", ""),
                "time": game.get("end_time", 0), "pgn": game["pgn"],
                "outcome": "Won" if me["result"] == "win" else
                           "Lost" if them["result"] == "win" else "Draw"})
            if len(games) == limit:
                return games
    return games


def read_clipboard():
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetClipboardData.restype = kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(13)  # Unicode text
        pointer = handle and kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


# In AppData, so choices survive updates and fresh downloads into another folder.
SETTINGS = Path(os.environ.get("APPDATA", Path.home()), "ChessAnalyzer", "settings.json")


def load_settings():
    for file in (SETTINGS, app_folder() / "settings.json"):  # the second is where 1.0.1 saved
        try:
            found = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(found, dict):
            return found
    return {}


def find_engine():
    local = sorted((app_folder() / "engine").rglob("stockfish*.exe"))
    return str(local[0]) if local else shutil.which("stockfish")


def chance_of(score):
    cp = score.white().score(mate_score=10000)
    return 1 / (1 + math.exp(-0.00368208 * max(-2000, min(2000, cp))))  # Lichess's curve


def describe(score):
    score = score.white()
    if score.is_mate():
        winner = "White" if score.mate() > 0 else "Black"
        return f"{winner} mates in {abs(score.mate())}"
    return f"{score.score() / 100:+.2f}"


def short(score):
    score = score.white()
    return f"M{abs(score.mate())}" if score.is_mate() else f"{abs(score.score()) / 100:.1f}"


def analyze(engine, board):
    """Return (best move or None, headline, detail, score or None)."""
    # Stockfish can crash on impossible positions, so never send it one.
    if not board.is_valid():
        problems = board.status().name or str(board.status())
        problems = problems.lower().replace("_", " ").replace("|", ", ")
        return None, "Illegal position", problems, None
    if board.is_game_over():
        return None, "Game over", board.result(), None
    info = engine.analyse(board, chess.engine.Limit(time=THINK_SECONDS))
    best = info["pv"][0]
    return (best, f"Best move: {board.san(best)}    {describe(info['score'])}",
            f"Depth {info['depth']}. Line: {board.variation_san(info['pv'][:8])}", info["score"])


def parse_pgn(text):
    """Return (positions, moves); positions has one more entry than moves."""
    game = chess.pgn.read_game(io.StringIO(text))
    if game is None or game.errors or not game.next():
        raise ValueError("that doesn't look like a game's PGN")
    board = game.board()
    if type(board) is not chess.Board or board.chess960 or not board.is_valid():
        raise ValueError("only standard chess from a legal position is supported")
    positions, moves = [board.copy()], list(game.mainline_moves())
    for move in moves:
        board.push(move)
        positions.append(board.copy())
    return positions, moves


def evaluate(engine, board):
    outcome = board.outcome()
    if outcome:
        chance = 0.5 if outcome.winner is None else float(outcome.winner)
        return Result(chance, None, None, "Game over: " + outcome.result(), "", "")
    lines = engine.analyse(board, chess.engine.Limit(time=REVIEW_SECONDS), multipv=2)
    top = lines[0]
    second = chance_of(lines[1]["score"]) if len(lines) > 1 else None
    return Result(chance_of(top["score"]), top["pv"][0], second,
                  describe(top["score"]), short(top["score"]),
                  board.variation_san(top["pv"][:6]))


def is_sacrifice(board, move):
    """Does this move leave a piece where taking it wins material for the opponent?"""
    piece = board.piece_at(move.from_square)
    if piece.piece_type in (chess.PAWN, chess.KING):
        return False
    taken = board.piece_type_at(move.to_square)
    after = board.copy(stack=False)
    after.push(move)
    takers = [VALUES[after.piece_type_at(m.from_square)] for m in after.legal_moves
              if m.to_square == move.to_square]
    if not takers or VALUES[piece.piece_type] - VALUES.get(taken, 0) < 2:
        return False
    return not after.attackers(piece.color, move.to_square) or min(takers) < VALUES[piece.piece_type]


def classify(board, move, before, after, previous):
    """Return (rating name, winning chance the mover gave away)."""
    def mine(chance):
        return chance if board.turn == chess.WHITE else 1 - chance

    left = board.copy(stack=False)
    left.push(move)
    mate = left.is_checkmate()
    top = move == before.best
    drop = 0.0 if top or mate else max(0.0, mine(before.chance) - mine(after.chance))
    if not mate and drop < 0.02:
        if mine(after.chance) >= 0.5 and mine(before.chance) < 0.95 and is_sacrifice(board, move):
            return "Brilliant", drop
        recapture = (bool(board.move_stack) and board.is_capture(move)
                     and board.peek().to_square == move.to_square)
        if (top and before.second is not None and not recapture
                and mine(before.chance) - mine(before.second) >= 0.15):
            return "Great", drop
    if top or mate:
        return "Best", drop
    if drop < 0.02:
        return "Excellent", drop
    if drop < 0.05:
        return "Good", drop
    # A miss: the opponent just slipped and the chance to punish it was let go.
    if drop >= 0.10 and previous in BAD and mine(after.chance) >= 0.4:
        return "Miss", drop
    return ("Inaccuracy" if drop < 0.10 else "Mistake" if drop < 0.20 else "Blunder"), drop


VERDICTS = {"Brilliant": "is brilliant", "Great": "is a great move", "Best": "is the best move",
            "Excellent": "is excellent", "Good": "is good", "Inaccuracy": "is an inaccuracy",
            "Mistake": "is a mistake", "Miss": "is a miss", "Blunder": "is a blunder"}


def resource(name):
    """A file shipped with the program (unpacked to a temporary folder inside the exe)."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / name


@functools.lru_cache(maxsize=None)
def openings():
    """Position -> opening name, from Lichess's public-domain list."""
    book = {}
    for line in resource("openings.tsv").read_text(encoding="utf-8").splitlines():
        _, name, moves = line.split("\t")
        board = chess.Board()
        for token in moves.split():
            if not token.endswith("."):
                board.push_san(token)
        book[board.epd()] = name
    return book


def opening_of(board):
    return openings().get(board.epd())


def safe_on(board, square):
    """True if the side to move has no good way to take the piece that just arrived here."""
    takers = [VALUES[board.piece_type_at(m.from_square)] for m in board.legal_moves
              if m.to_square == square]
    piece = board.piece_at(square)
    return not takers or (bool(board.attackers(piece.color, square))
                          and min(takers) > VALUES[piece.piece_type])


def line_tactic(after, move):
    """'pins ...' or 'skewers ...' made by the bishop, rook or queen that just moved."""
    piece = after.piece_at(move.to_square)
    straight, diagonal = [(1, 0), (-1, 0), (0, 1), (0, -1)], [(1, 1), (1, -1), (-1, 1), (-1, -1)]
    directions = {chess.ROOK: straight, chess.BISHOP: diagonal,
                  chess.QUEEN: straight + diagonal}.get(piece.piece_type, [])
    for df, dr in directions:
        file, rank = chess.square_file(move.to_square), chess.square_rank(move.to_square)
        met = []
        while len(met) < 2:
            file, rank = file + df, rank + dr
            if not (0 <= file < 8 and 0 <= rank < 8):
                break
            if after.piece_at(chess.square(file, rank)):
                met.append(chess.square(file, rank))
        if len(met) < 2 or any(after.color_at(s) == piece.color for s in met):
            continue
        if chess.BB_SQUARES[move.from_square] & chess.ray(move.to_square, met[0]):
            continue  # it only slid along a line it was already on
        front, back = (after.piece_type_at(s) for s in met)
        names = chess.piece_name(front), chess.piece_name(back)
        if front == chess.PAWN or back == chess.PAWN:
            continue
        if back == chess.KING or (VALUES[back] > VALUES[front] and VALUES[back] > VALUES[piece.piece_type]):
            return f"pins the {names[0]} to the {names[1]}"
        # a skewer only counts if the piece behind is worth taking
        if (VALUES[front] > VALUES[back] and VALUES[front] > VALUES[piece.piece_type]
                and (VALUES[back] > VALUES[piece.piece_type]
                     or not after.attackers(not piece.color, met[1]))):
            return f"skewers the {names[0]} and the {names[1]} behind it"
    return None


def tactics(board, move):
    """Named tactics this move creates: forks, pins, skewers and discoveries."""
    after = board.copy(stack=False)
    after.push(move)
    mover = board.turn
    piece = after.piece_type_at(move.to_square)
    found = []
    checkers = after.checkers()
    if len(checkers) > 1:
        found.append("gives double check")
    elif checkers and move.to_square not in checkers and not board.is_castling(move):
        found.append("gives a discovered check")

    def worth_attacking(square, attacker):
        kind = after.piece_type_at(square)
        return kind != chess.PAWN and (kind == chess.KING or VALUES[kind] > VALUES[attacker]
                                       or not after.attackers(not mover, square))

    if safe_on(after, move.to_square):
        targets = [s for s in after.attacks(move.to_square)
                   if after.color_at(s) == (not mover) and worth_attacking(s, piece)]
        if len(targets) > 1:
            targets.sort(key=lambda s: -VALUES[after.piece_type_at(s)])
            first, second = (chess.piece_name(after.piece_type_at(s)) for s in targets[:2])
            royal = " (a royal fork)" if (first, second) == ("king", "queen") else ""
            found.append(f"forks the {first} and the {second}{royal}")
        else:
            line = line_tactic(after, move)
            if line:
                found.append(line)
    for slider in after.pieces(chess.BISHOP, mover) | after.pieces(chess.ROOK, mover) | after.pieces(chess.QUEEN, mover):
        if slider == move.to_square or board.is_castling(move):
            continue
        for target in after.attacks(slider) - board.attacks(slider):
            if (after.color_at(target) == (not mover) and after.piece_type_at(target) != chess.KING
                    and chess.between(slider, target) & chess.BB_SQUARES[move.from_square]
                    and worth_attacking(target, after.piece_type_at(slider))):
                found.append("uncovers a discovered attack on the "
                             + chess.piece_name(after.piece_type_at(target)))
                return found
    return found


def mate_name(board, move):
    """The classic name of a checkmating move, or None."""
    after = board.copy(stack=False)
    after.push(move)
    if not after.is_checkmate():
        return None
    loser, king = after.turn, after.king(after.turn)
    piece = after.piece_type_at(move.to_square)
    around = chess.SquareSet(chess.BB_KING_ATTACKS[king])
    if piece == chess.KNIGHT and all(after.color_at(s) == loser for s in around):
        return "a smothered mate"
    if piece == chess.QUEEN and board.fullmove_number <= 2:
        return "the Fool's Mate"
    if (piece == chess.QUEEN and board.fullmove_number <= 4
            and move.to_square == (chess.F7 if loser == chess.BLACK else chess.F2)):
        return "the Scholar's Mate"
    home = 7 if loser == chess.BLACK else 0
    ahead = [s for s in around if chess.square_rank(s) != home]
    if (piece in (chess.ROOK, chess.QUEEN) and chess.square_rank(king) == home
            and chess.square_rank(move.to_square) == home
            and all(after.color_at(s) == loser for s in ahead)):
        return "a back-rank mate"
    return None


def hanging(board, square):
    """Can the side to move win material by taking what stands on this square?"""
    piece = board.piece_at(square)
    takers = [VALUES[board.piece_type_at(m.from_square)] for m in board.legal_moves
              if m.to_square == square]
    if not piece or not takers:
        return False
    return not board.attackers(piece.color, square) or min(takers) < VALUES[piece.piece_type]


def actions(board, move):
    """What a move does, as up to two phrases such as 'wins the knight'. Named tactics first."""
    piece = board.piece_type_at(move.from_square)
    after = board.copy(stack=False)
    after.push(move)
    found = []
    if board.is_castling(move):
        found.append("castles kingside" if board.is_kingside_castling(move) else "castles queenside")
    if move.promotion:
        found.append("promotes to a " + chess.piece_name(move.promotion))
    if board.is_en_passant(move):
        found.append("captures en passant")
    elif board.is_capture(move):
        taken = board.piece_type_at(move.to_square)
        free = not any(m.to_square == move.to_square for m in after.legal_moves)
        found.append(("wins the " if free else "captures the ") + chess.piece_name(taken))
    named = tactics(board, move)
    found += named
    if after.is_check() and not any("check" in t or "king" in t for t in named):
        found.append("gives check")
    for square in () if named else after.attacks(move.to_square):
        target = after.piece_at(square)
        if (target and target.color != board.turn and target.piece_type != chess.KING
                and (VALUES[target.piece_type] > VALUES[piece]
                     or not after.attackers(target.color, square))):
            found.append("attacks the " + chess.piece_name(target.piece_type))
            break
    home = 0 if board.turn == chess.WHITE else 7
    flank = (chess.B2, chess.G2) if board.turn == chess.WHITE else (chess.B7, chess.G7)
    if piece == chess.BISHOP and move.to_square in flank:
        found.append("fianchettoes the bishop")
    elif piece in (chess.KNIGHT, chess.BISHOP) and chess.square_rank(move.from_square) == home:
        found.append("develops the " + chess.piece_name(piece))
    if piece == chess.PAWN and move.to_square in (chess.D4, chess.E4, chess.D5, chess.E5):
        found.append("fights for the centre")
    return " and ".join(found[:2])


def standing(chance):
    """'The game is balanced' and friends, from White's winning chance."""
    lead, edge = "White" if chance >= 0.5 else "Black", abs(chance - 0.5)
    if edge < 0.12:
        return "the game balanced"
    degree = "slightly better" if edge < 0.22 else "clearly better" if edge < 0.38 else "winning"
    return f"{lead} {degree}"


def material(board, color):
    """Points of material `color` is ahead by."""
    return sum(VALUES[p.piece_type] * (1 if p.color == color else -1)
               for p in board.piece_map().values() if p.piece_type != chess.KING)


def narrate(board, move):
    """One sentence on what a move in a line does."""
    mover = "White" if board.turn == chess.WHITE else "Black"
    after = board.copy(stack=False)
    after.push(move)
    if after.is_checkmate():
        named = mate_name(board, move)
        return f"{mover} delivers checkmate" + (f": {named}." if named else ".")
    earlier = board.copy()
    previous = earlier.pop() if earlier.move_stack else None
    if (previous and previous.to_square == move.to_square and earlier.is_capture(previous)
            and board.is_capture(move)):  # answering a capture, not just taking a new arrival
        check = " with check" if after.is_check() else ""
        return f"{mover} takes back on {chess.square_name(move.to_square)}{check}."
    why = actions(board, move)
    if why:
        return f"{mover} {why}."
    name = chess.piece_name(board.piece_type_at(move.from_square))
    return f"{mover} moves the {name} to {chess.square_name(move.to_square)}."


def threat_of(engine, board):
    """What the side that just moved would do next if the opponent did nothing, or None."""
    if board.is_check() or board.is_game_over():
        return None
    passed = board.copy(stack=False)
    passed.turn, passed.ep_square = not passed.turn, None
    if not passed.is_valid() or passed.is_game_over():
        return None
    info = engine.analyse(passed, chess.engine.Limit(time=THREAT_SECONDS))
    move, mate = info["pv"][0], info["score"].relative.mate()
    mover, other = ("White", "Black") if passed.turn == chess.WHITE else ("Black", "White")
    if mate is not None and mate > 0:
        threat = f"to force checkmate, starting with {passed.san(move)}"
    elif passed.is_capture(move) and hanging(passed, move.to_square):
        name = chess.piece_name(passed.piece_type_at(move.to_square))
        threat = f"to win the {name} on {chess.square_name(move.to_square)} with {passed.san(move)}"
    else:
        return None
    return f"If {other} ignores it, {mover} threatens {threat}."


def explain(engine, board, best):
    """Why `best` is best: what it does, the likely continuation and where that leads."""
    info = engine.analyse(board, chess.engine.Limit(time=EXPLAIN_SECONDS), root_moves=[best])
    mover = "White" if board.turn == chess.WHITE else "Black"
    san, why = board.san(best), actions(board, best)
    intro = [f"{mover} plays {san}, which {why}." if why else
             f"{san} is a quiet move: no capture or check, it improves {mover}'s position."]
    arrived = board.copy(stack=False)
    arrived.push(best)
    if opening_of(arrived):
        intro.insert(0, f"Opening: {opening_of(arrived)}.")
    walk, steps, ahead = board.copy(), [], list(info["pv"])
    for i in range(12):
        if not ahead:  # Stockfish often reports only a move or two, so ask again from here
            if walk.is_game_over():
                break
            ahead = list(engine.analyse(walk, chess.engine.Limit(time=THREAT_SECONDS))["pv"])
        move = ahead.pop(0)
        # About four moves each, but never stop in the middle of an exchange.
        if i >= 8 and not walk.is_capture(move):
            break
        number = f"{walk.fullmove_number}{'.' if walk.turn else '...'}"
        steps.append({"move": f"{number} {walk.san(move)}", "text": narrate(walk, move)})
        named = opening_of(walk)
        walk.push(move)
        if opening_of(walk) and opening_of(walk) != named:
            steps[-1]["text"] += f" ({opening_of(walk)})"
        if i == 0:
            threat = threat_of(engine, walk)
            if threat:
                intro.append(threat)
    chance = chance_of(info["score"])
    if walk.is_checkmate():
        outcome = [f"This line ends with {'Black' if walk.turn else 'White'} giving checkmate."]
    else:
        gain = material(walk, board.turn) - material(board, board.turn)
        points = f"{abs(gain)} point{'s' if abs(gain) != 1 else ''} of material"
        outcome = [f"By the end of this line {mover} has gained {points}." if gain > 0 else
                   f"By the end of this line {mover} has given up {points}, the best deal available."
                   if gain < 0 else "Material stays even through this line."]
        outcome.append(f"The engine judges {standing(chance)} ({describe(info['score'])}).")
    return {"title": san, "intro": intro, "steps": steps, "outcome": outcome}


def comment(board, move, flag, before, after):
    """A few plain sentences about one move."""
    mover, other = ("White", "Black") if board.turn == chess.WHITE else ("Black", "White")
    left = board.copy(stack=False)
    left.push(move)
    if left.is_checkmate():
        named = mate_name(board, move)
        return f"Checkmate! {mover} wins the game." + (f" This is {named}." if named else "")
    if left.is_stalemate():
        return "Stalemate, so the game is a draw."
    best = before.best if before.best != move else None
    said = []
    name = opening_of(left)
    if name and name != opening_of(board):
        said.append(f"Opening: {name}.")
    if flag in ("Inaccuracy", *BAD):
        if f"{other} mates" in after.text:
            said.append(f"This lets {other} force checkmate.")
        elif after.best and left.is_capture(after.best) and hanging(left, after.best.to_square):
            name = chess.piece_name(left.piece_type_at(after.best.to_square))
            square = chess.square_name(after.best.to_square)
            said.append(f"Now {other} can win the {name} on {square} with {left.san(after.best)}.")
        elif after.best:
            why = actions(left, after.best)
            said.append(f"{other}'s strongest reply is {left.san(after.best)}"
                        + (f", which {why}." if why else "."))
        if f"{mover} mates" in before.text and f"{mover} mates" not in after.text:
            said.append(f"{mover} had a forced checkmate here.")
        if best:
            why = actions(board, best)
            said.append(f"{board.san(best)} was better" + (f": it {why}." if why else "."))
    else:
        why = actions(board, move)
        if flag == "Brilliant":
            said.append("A real sacrifice: the piece can be taken, but it's worth it.")
        elif flag == "Great":
            said.append("A key find. The next-best move was clearly worse.")
        if why:
            said.append(f"This {why}.")
        if best:
            said.append(f"{board.san(best)} was slightly stronger.")
    verdict = standing(after.chance)
    said.append("The game is balanced." if verdict.startswith("the game") else
                verdict.replace(" ", " is ", 1) + ".")
    return " ".join(said)


def accuracy_of(drops):
    """Game accuracy 0..100 from each move's lost winning chance, or None with no moves."""
    scores = [max(0.0, min(100.0, 103.1668 * math.exp(-4.354 * d) - 3.1669)) for d in drops]
    if not scores:
        return None
    harmonic = len(scores) / sum(1 / max(s, 1) for s in scores)
    return min(100.0, (sum(scores) / len(scores) + harmonic) / 2)


def expected_accuracy(elo):
    for (low, a), (high, b) in zip(EXPECTED, EXPECTED[1:]):
        if elo <= high:
            return a + (b - a) * max(0, elo - low) / (high - low)
    return EXPECTED[-1][1]


def grade(accuracy, elo):
    """C means played as usual for this rating; 100% is always S+."""
    expected = expected_accuracy(elo)
    gap = accuracy - expected
    middle = GRADES.index("C")
    step = middle + (gap / (100 - expected) * (len(GRADES) - 1 - middle) if gap > 0 else gap / 2.5)
    return GRADES[max(0, min(len(GRADES) - 1, round(step)))]


def game_rating(accuracy, elo):
    return max(100, min(3500, round((elo + 30 * (accuracy - expected_accuracy(elo))) / 50) * 50))


def locked(method):
    """The window calls these from several threads; run them one at a time, return the state."""
    @functools.wraps(method)
    def wrapper(self, *args):
        with self._lock:
            try:
                extra = method(self, *args) or {}
            except chess.engine.EngineError as error:
                self._headline, self._detail = "Engine error", f"Restart the app. {error}"
                extra = {"over": True}
            return {**self._state(), **extra}
    return wrapper


class Api:
    """Everything the page can call. Underscored attributes stay private to Python."""

    def __init__(self, engine):
        self._engine = engine
        self._lock = threading.RLock()
        self._window = None
        self._update = None
        self._elo = 800
        self._board = chess.Board()
        self._change("Ready", "Paste a game to review it, or move pieces and press Analyze.")

    # ---- state ----
    def _forget_review(self):
        self._positions, self._moves, self._results, self._flags, self._drops = [], [], [], [], []
        self._index = 0
        self._players = None  # [White's name, Black's name] while a game is being reviewed

    def _change(self, headline="", detail=""):
        """The board was changed by hand, which leaves any game review."""
        self._forget_review()
        self._arrow = self._badge = self._bar = self._explain = None
        self._best_shown = False
        self._headline = headline or ("White to move" if self._board.turn else "Black to move")
        self._detail = detail

    def _summary(self):
        if not self._flags:
            return None
        sides = [[(f, d) for i, (f, d) in enumerate(zip(self._flags, self._drops))
                  if self._positions[i].turn == color] for color in (chess.WHITE, chess.BLACK)]
        accuracy = [accuracy_of([d for _, d in side]) for side in sides]
        graded = [a is not None and self._elo is not None for a in accuracy]
        return {
            "accuracy": ["-" if a is None else f"{a:.1f}" for a in accuracy],
            "counts": {name: [sum(f == name for f, _ in side) for side in sides] for name in RATINGS},
            "rating": [game_rating(a, self._elo) if ok else "-" for a, ok in zip(accuracy, graded)],
            "grade": [grade(a, self._elo) if ok else "-" for a, ok in zip(accuracy, graded)],
            "moves": [{"san": self._positions[i].san(move), "flag": flag,
                       "number": self._positions[i].fullmove_number,
                       "white": self._positions[i].turn}
                      for i, (move, flag) in enumerate(zip(self._moves, self._flags))],
        }

    def _state(self):
        board = self._board
        pair = lambda move: [move.from_square, move.to_square] if move else None
        capture = False
        if board.move_stack:
            earlier = board.copy()
            capture = earlier.is_capture(earlier.pop())
        return {
            "capture": capture, "check": board.is_check(), "mate": board.is_checkmate(),
            "showing_best": self._best_shown, "explain": self._explain,
            "pieces": [board.piece_at(s).symbol() if board.piece_at(s) else "" for s in chess.SQUARES],
            "legal": [pair(m) for m in board.legal_moves] if board.is_valid() else [],
            "fen": board.fen(), "turn": board.turn,
            "last": pair(board.peek()) if board.move_stack else None,
            "arrow": pair(self._arrow), "badge": self._badge, "bar": self._bar,
            "headline": self._headline, "detail": self._detail,
            "review": self._summary(), "index": self._index, "over": False, "players": self._players,
            "progress": ([len(self._results), len(self._positions)]
                         if self._positions and not self._flags else None),
        }

    @locked
    def state(self):
        pass

    def assets(self):
        pieces = {s: f'<svg width="45" height="45" viewBox="0 0 45 45">{g}</svg>' for s, g in chess.svg.PIECES.items()}
        settings = load_settings()
        return {"pieces": pieces, "ratings": RATINGS, "strengths": list(STRENGTHS), "version": VERSION,
                "packs": list_packs(app_folder() / "packs"), "settings": settings}

    def games(self, username):
        try:
            found = recent_games(username)
        except ValueError as error:
            return {"games": [], "error": str(error)}
        except KeyError:
            return {"games": [], "error": "chess.com sent something unexpected."}
        except OSError as error:
            reason = {404: "No chess.com player has that username.",
                      429: "chess.com is busy. Try again in a minute."}.get(getattr(error, "code", 0))
            return {"games": [], "error": reason or "Couldn't reach chess.com. Check your internet."}
        return {"games": found, "error": None if found else "No recent games found."}

    def paste(self):
        return read_clipboard()

    # ---- looks ----
    def pack(self, name):
        return load_pack(app_folder() / "packs", name)

    def save_settings(self, changed):
        """Merge the changed choices into the settings file."""
        with self._lock:
            try:
                SETTINGS.parent.mkdir(parents=True, exist_ok=True)
                SETTINGS.write_text(json.dumps({**load_settings(), **changed}), encoding="utf-8")
            except OSError:
                pass  # can't write: the choice just lasts for this session

    def open_packs(self):
        folder = app_folder() / "packs"
        folder.mkdir(exist_ok=True)
        os.startfile(folder)

    # ---- updates (not locked, so a slow network never freezes the board) ----
    def check_update(self):
        if not getattr(sys, "frozen", False):  # running from source: use git instead
            return {"version": None, "error": "Updates only work in the exe."}
        try:
            self._update = find_update(json.loads(download(LATEST_RELEASE, 10)))
        except (OSError, ValueError):  # offline, rate limited or nothing released yet
            return {"version": None, "error": "Couldn't reach GitHub. Try again later."}
        return {"version": self._update and self._update["version"], "error": None}

    def install_update(self):
        """Return an error message, or None after starting the new version."""
        if not self._update:
            return "No update to install."
        exe = Path(sys.executable)
        try:
            install(download(self._update["url"], 60), self._update["sha256"], exe)
            # The variable makes the new copy unpack itself instead of reusing this one's files.
            subprocess.Popen([str(exe)], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
        except (OSError, ValueError) as error:
            return f"Update failed: {error}"
        threading.Timer(0.5, self._window.destroy).start()
        return None

    # ---- playing and editing ----
    @locked
    def move(self, start, end):
        # shortcut: always promotes to a queen, add a picker if underpromotion matters.
        for promotion in (None, chess.QUEEN):
            move = chess.Move(start, end, promotion)
            if self._board.is_valid() and move in self._board.legal_moves:
                self._board.push(move)
                return self._change(detail=opening_of(self._board) or "")

    @locked
    def edit(self, square, symbol):
        if square not in chess.SQUARES or symbol not in (*"PNBRQKpnbrqk", ""):
            return
        if symbol:
            self._board.set_piece_at(square, chess.Piece.from_symbol(symbol))
        else:
            self._board.remove_piece_at(square)
        # An edited position has no history; drop rights the pieces no longer support.
        self._board.castling_rights = self._board.clean_castling_rights()
        self._board.ep_square = None
        self._board.clear_stack()
        self._change()

    @locked
    def toggle_turn(self):
        self._board.turn = not self._board.turn
        self._board.ep_square = None
        self._board.clear_stack()
        self._change()

    @locked
    def undo(self):
        if self._board.move_stack:
            self._board.pop()
            self._change()

    @locked
    def reset(self, empty=False):
        self._board = chess.Board(None) if empty else chess.Board()
        self._change()

    @locked
    def load_fen(self, text):
        try:
            self._board = chess.Board(text.strip())
        except ValueError as error:
            self._headline, self._detail = "Bad FEN", str(error)
            return
        self._change()

    @locked
    def analyze(self):
        self._analyze()

    def _analyze(self):
        if self._positions and not self._flags:
            self._forget_review()
        self._arrow, self._headline, self._detail, score = analyze(self._engine, self._board)
        self._badge = self._explain = None
        self._best_shown = False
        self._bar = score and [chance_of(score), short(score)]

    @locked
    def bot_move(self, white, black):
        outcome = self._board.outcome(claim_draw=True)
        if outcome or not self._board.is_valid():
            reason = (f"{outcome.result()} by {outcome.termination.name.lower().replace('_', ' ')}"
                      if outcome else "Illegal position")
            self._headline, self._detail = "Game over", reason
            return {"over": True}
        elo = STRENGTHS[white if self._board.turn else black]
        # python-chess applies these to this call only, so analysis stays full strength.
        options = {"UCI_LimitStrength": True, "UCI_Elo": elo} if elo else {}
        played = self._engine.play(self._board, chess.engine.Limit(time=BOT_SECONDS),
                                   options=options, info=chess.engine.INFO_SCORE)
        side = "White" if self._board.turn else "Black"
        headline = f"{self._board.fullmove_number}. {side} played {self._board.san(played.move)}"
        self._board.push(played.move)
        self._change(headline, opening_of(self._board) or "")
        score = played.info.get("score")
        self._bar = score and [chance_of(score), short(score)]

    # ---- game review ----
    @locked
    def review(self, text):
        try:
            positions, moves = parse_pgn(text)
        except ValueError as error:
            self._headline, self._detail = "Can't review that", str(error)
            return
        self._board = positions[0].copy()
        self._change("Reviewing game...")
        self._positions, self._moves = positions, moves
        headers = chess.pgn.read_headers(io.StringIO(text))
        self._players = [side if headers.get(side, "?") in ("?", "") else headers[side]
                         for side in ("White", "Black")]

    @locked
    def review_step(self):
        """Analyze one more position; the page calls this until progress is gone."""
        if not self._positions or self._flags:
            return
        self._results.append(evaluate(self._engine, self._positions[len(self._results)]))
        if len(self._results) < len(self._positions):
            return
        for i, move in enumerate(self._moves):
            flag, drop = classify(self._positions[i], move, self._results[i], self._results[i + 1],
                                  self._flags[-1] if self._flags else None)
            self._flags.append(flag)
            self._drops.append(drop)
        self._show(0)

    def _show(self, index):
        """The position after `index` moves; the arrow is what should have been played."""
        self._index = max(0, min(len(self._moves), index))
        self._board = self._positions[self._index].copy()
        result = self._results[self._index]
        self._bar = [result.chance, result.short]
        self._arrow = self._badge = self._explain = None
        self._best_shown = False
        if not self._index:
            named = [n for n in map(opening_of, self._positions) if n]
            opening = f"Opening: {named[-1]}. " if named else ""
            self._headline, self._detail = "Review ready", opening + "Press ▶ or the Right arrow key."
            return
        before, move = self._positions[self._index - 1], self._moves[self._index - 1]
        previous = self._results[self._index - 1]
        self._badge = self._flags[self._index - 1]
        self._headline = f"{before.san(move)} {VERDICTS[self._badge]}"
        self._detail = comment(before, move, self._badge, previous, result)
        if previous.best and previous.best != move:
            self._arrow = previous.best

    @locked
    def show(self, index):
        if self._flags:
            self._show(index)

    @locked
    def show_best(self):
        """Explain the engine's choice (replacing the played move in a review), or go back."""
        if not self._flags:
            if self._best_shown:
                return self._change()
            self._analyze()
            if self._arrow:
                self._explain = explain(self._engine, self._board, self._arrow)
                self._best_shown = True
            return
        if self._best_shown or not self._index:
            return self._show(self._index)
        before, move = self._positions[self._index - 1], self._moves[self._index - 1]
        previous = self._results[self._index - 1]
        if previous.best is None:
            return
        found = explain(self._engine, before, previous.best)
        self._explain, self._best_shown = found, True
        self._board = before.copy()
        self._board.push(previous.best)
        self._arrow, self._badge = previous.best, "Best"
        self._bar = [previous.chance, previous.short]
        if previous.best == move:
            self._headline = f"{before.san(move)} was already the best move"
        else:
            self._headline = f"You could have played {before.san(previous.best)}"
            result = standing(self._results[self._index].chance)
            found["outcome"].append(f"The game move {before.san(move)} left {result} instead.")
        self._detail = " ".join(found["intro"])

    @locked
    def next_mistake(self):
        for i in range(self._index, len(self._flags)):
            if self._flags[i] in BAD:
                return self._show(i + 1)
        if self._flags:
            self._headline, self._detail = "No more mistakes", "Nothing bad after this move."

    @locked
    def set_elo(self, text):
        text = str(text).strip()
        self._elo = int(text) if text.isdecimal() and 100 <= int(text) <= 3500 else None

    # ---- window ----
    def window_style(self, overlay, dark):
        if not self._window:
            return
        # pywebview's own on_top setter deadlocks when called from the page, so ask Windows.
        user32 = ctypes.windll.user32
        handle = self._window.native.Handle.ToInt32()
        topmost = ctypes.c_void_p(-1 if overlay else -2)
        user32.SetWindowPos(handle, topmost, 0, 0, 0, 0, 0x13)  # keep position, size and focus
        user32.SetWindowLongW(handle, -20, user32.GetWindowLongW(handle, -20) | 0x80000)  # layered
        user32.SetLayeredWindowAttributes(handle, 0, 225 if overlay else 255, 2)
        value = ctypes.c_int(bool(dark))  # match the title bar
        ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, 20, ctypes.byref(value), 4)


def open_window(engine, **options):
    api = Api(engine)
    page = resource("ui.html")
    api._window = webview.create_window(
        "Chess Analyzer", html=page.read_text(encoding="utf-8"), js_api=api,
        width=1060, height=760, min_size=(860, 600), background_color="#302e2b", **options)
    return api


def check_page(api):
    """Drive the real page and make sure clicks reach Python and come back."""
    def js(code):
        return api._window.evaluate_js(code)

    def wait(condition, seconds=40):
        end = time.time() + seconds
        while not js(condition):
            assert time.time() < end, "timed out waiting for " + condition
            time.sleep(0.1)

    wait("!!(window.state && document.querySelectorAll('#board .piece').length === 32)")
    js("squareClick(12); squareClick(28)")  # e2-e4
    wait("state.fen.startsWith('rnbqkbnr/pppppppp/8/8/4P3')")
    js("$('pgn').value = '1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7# 1-0'; $('reviewButton').click()")
    wait("!!state.review")
    assert js("document.querySelector('#board .piece').getBBox().width <= 45")
    assert js("!$('overlay').checked && $('dark').checked && $('sound').checked")
    assert js("$('report').textContent.includes('Blunder') && $('moves').children.length > 0")
    js("$('mistake').click()")
    wait("state.badge === 'Blunder' && !!document.querySelector('#board .badge')")
    js("$('best').click()")
    wait("state.showing_best && $('best').textContent === 'Back to game'")
    assert js("!$('explain').hidden && $('explain').querySelectorAll('.step').length > 1")
    js("$('best').click()")
    wait("!state.showing_best")
    # Every rating's sound and animation has to run without a script error.
    js("for (const name in assets.ratings) { playRating(name); celebrate(name, 28); }")
    js("$('boardTheme').value = 'Blue'; drawBoard()")
    assert js("$('board').innerHTML.includes('#8ca2ad')")
    js("pack = {pieces: {P: 'data:image/png;base64,'}, ratings: {Best: 'data:image/png;base64,'}, board: null};"
       "drawBoard(); drawReport()")
    assert js("!!document.querySelector('#board .piece image') && !!document.querySelector('#report img')")
    js("showGames([{color: 'black', opponent: '<b>x</b>', opponentRating: 900, rating: 1234, kind: 'rapid',"
       " time: 0, outcome: 'Won', pgn: '1. f3 e5 2. g4 Qh4# 0-1'}])")
    assert js("$('games').textContent.includes('<b>x</b>')")  # shown as text, not run as HTML
    js("$('games').firstElementChild.click()")
    wait("!!state.review && state.review.moves.length === 4")
    assert js("flipped && $('elo').value === '1234' && $('reviewTab').classList.contains('active')")
    js("$('username').value = 'me_1'; $('username').oninput()")
    wait_for = time.time() + 10
    while load_settings().get("username") != "me_1" or load_settings().get("elo") != "1234":
        assert time.time() < wait_for, load_settings()
        time.sleep(0.1)
    js("window.calls = 0; window.reply = {error: null, games: [{color: 'white', opponent: 'a', time: 5,"
       " outcome: 'Won', pgn: ''}]}; api.games = async () => { calls++; return reply; };"
       " $('username').value = 'me_1'; $('loadGames').click()")
    wait("$('loadGames').textContent === 'Refresh'")
    js("noticeReturn(true)")  # only just here: nothing to do
    assert js("calls") == 1
    js("reply = {error: null, games: [{...reply.games[0], opponent: 'b', time: 9}, reply.games[0]]};"
       " lastSeen -= AWAY_MS; noticeReturn(false)")  # long gone, but still not looking
    assert js("calls") == 1
    js("noticeReturn(true)")
    wait("$('gamesStatus').textContent.startsWith('1 new game!') && $('games').children.length === 2")
    js("reply = {error: 'offline', games: []}; $('loadGames').click()")
    wait("$('gamesStatus').textContent === 'offline'")
    assert js("$('games').children.length") == 2
    for reply, shown in (("{version: null, error: null}", "You're up to date"),
                         ("{version: null, error: 'No internet'}", "No internet"),
                         ("{version: '9.9.9', error: null}", "Version 9.9.9 is available")):
        js(f"api.check_update = async () => ({reply}); $('checkUpdate').click()")
        wait(f"$('checkResult').textContent.startsWith(\"{shown}\")")
    assert js("!$('update').hidden && !$('checkUpdate').disabled")
    js("$('dark').click()")
    wait("document.body.classList.contains('light')")
    assert js("errors.join('; ')") == "", js("errors.join('; ')")


def check(engine):
    with tempfile.TemporaryDirectory() as folder:  # never touch the real settings
        global SETTINGS
        real, SETTINGS = SETTINGS, Path(folder, "sub", "settings.json")
        try:
            run_checks(engine)
        finally:
            SETTINGS = real
    print("all checks passed")


def run_checks(engine):
    assert GRADES[0] == "F-" and GRADES[-1] == "S+"
    assert grade(100, 100) == grade(100, 3000) == "S+" and grade(0, 800) == "F-"
    assert grade(expected_accuracy(1200), 1200) == "C"
    assert GRADES.index(grade(85, 800)) > GRADES.index(grade(85, 2000))
    assert accuracy_of([]) is None and accuracy_of([0, 0]) > 99.9
    assert accuracy_of([0.4, 0.4]) < 60
    # A knight put where a pawn takes it is a sacrifice; a developing move is not.
    assert is_sacrifice(chess.Board("4k3/8/3p4/8/8/5N2/8/4K3 w - - 0 1"),
                        chess.Move.from_uci("f3e5"))
    assert not is_sacrifice(chess.Board(), chess.Move.from_uci("g1f3"))

    def release(tag, name="ChessAnalyzer.exe", digest="sha256:ab", host=REPO):
        url = f"https://github.com/{host}/releases/download/{tag}/{name}"
        return {"tag_name": tag, "assets": [{"name": name, "digest": digest,
                                             "browser_download_url": url}]}

    assert find_update(release("v1.0.1"), "1.0.0")["version"] == "1.0.1"
    assert find_update(release("v1.10.0"), "1.9.0")
    for ignored in (release("v1.0.0"), release("v0.9.0"), release("nightly"), {},
                    release("v2.0.0", name="other.exe"), release("v2.0.0", digest=None),
                    release("v2.0.0", host="someone/else")):
        assert find_update(ignored, "1.0.0") is None, ignored
    with tempfile.TemporaryDirectory() as folder:
        exe = Path(folder, "ChessAnalyzer.exe")
        exe.write_bytes(b"old")
        try:
            install(b"tampered", hashlib.sha256(b"new").hexdigest(), exe)
            raise AssertionError("installed a file with the wrong checksum")
        except ValueError:
            assert exe.read_bytes() == b"old"
        install(b"new", hashlib.sha256(b"new").hexdigest(), exe)
        assert exe.read_bytes() == b"new" and exe.with_suffix(".old").read_bytes() == b"old"
        remove_leftover(exe)
        assert not exe.with_suffix(".old").exists()

    with tempfile.TemporaryDirectory() as folder:
        packs = Path(folder, "packs")
        Path(packs, "mine").mkdir(parents=True)
        Path(packs, "mine", "wN.svg").write_text("<svg/>")
        Path(packs, "mine", "brilliant.png").write_bytes(b"x")
        Path(folder, "wQ.svg").write_text("<svg/>")
        loaded = load_pack(packs, "mine")
        assert list(loaded["pieces"]) == ["N"] and list(loaded["ratings"]) == ["Brilliant"]
        assert loaded["pieces"]["N"].startswith("data:image/svg+xml;base64,") and not loaded["board"]
        assert load_pack(packs, "..") == {"pieces": {}, "ratings": {}, "board": None}

    def player(name, result):
        return {"username": name, "rating": 900, "result": result}

    def game(white, black, rules="chess", pgn="1. e4 *", end=1):
        return {"rules": rules, "pgn": pgn, "white": white, "black": black, "end_time": end}

    pages = {
        CHESSCOM + "me_1/games/archives": {"archives": [
            "https://elsewhere.example/x", CHESSCOM + "me_1/games/2026/11", CHESSCOM + "me_1/games/2026/12"]},
        CHESSCOM + "me_1/games/2026/11": {"games": [
            game(player("x", "agreed"), player("me_1", "agreed"), end=1)]},
        CHESSCOM + "me_1/games/2026/12": {"games": [
            game(player("Me_1", "win"), player("a", "resigned"), end=2),
            game(player("b", "win"), player("me_1", "checkmated"), end=3),
            game(player("me_1", "win"), player("c", "resigned"), rules="chess960", end=4)]},
    }
    fetch = lambda url, timeout: json.dumps(pages[url]).encode()
    mine = recent_games(" Me_1 ", fetch)
    assert [(g["opponent"], g["color"], g["outcome"]) for g in mine] == [
        ("b", "black", "Lost"), ("a", "white", "Won"), ("x", "black", "Draw")], mine
    assert len(recent_games("me_1", fetch, limit=1)) == 1
    for bad in ("", "a/b", "../x", "name?x=1"):
        try:
            recent_games(bad, fetch)
            raise AssertionError(f"accepted username {bad!r}")
        except ValueError:
            pass

    keeper = Api(engine)
    keeper.save_settings({"username": "me_1"})
    keeper.save_settings({"elo": "950"})
    assert load_settings() == {"username": "me_1", "elo": "950"}
    SETTINGS.unlink()

    assert Api(engine).check_update()["error"] or getattr(sys, "frozen", False)

    api = Api(engine)
    api.load_fen("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1")
    assert api.analyze()["arrow"] == [chess.A1, chess.A8]
    assert api.bot_move("Full", "Full")["last"] == [chess.A1, chess.A8]
    assert api.bot_move("Full", "Full")["detail"] == "1-0 by checkmate"
    assert api.reset(True) and api.analyze()["headline"] == "Illegal position"
    assert api.load_fen("nonsense")["headline"] == "Bad FEN"
    for bad in ("", "not a game", "1. e4 e5 2. Ke3"):
        assert api.review(bad)["headline"] == "Can't review that", bad
    api.reset()
    api.edit(chess.H1, "")
    assert "K" not in api.state()["fen"].split()[2]

    named = api.review('[White "alice"]\n[Black "bob"]\n\n1. e4 e5 *')
    assert named["players"] == ["alice", "bob"], named["players"]
    state = api.review("1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7# 1-0")
    assert state["players"] == ["White", "Black"], state["players"]
    while state["progress"]:
        state = api.review_step()
    flags = [m["flag"] for m in state["review"]["moves"]]
    assert flags[5] == "Blunder" and flags[6] == "Best", flags
    state = api.next_mistake()
    assert state["index"] == 6 and state["badge"] == "Blunder" and state["arrow"]
    assert state["headline"] == "Nf6 is a blunder" and "force checkmate" in state["detail"], state
    best = api.show_best()
    assert best["showing_best"] and best["headline"].startswith("You could have played"), best
    assert best["badge"] == "Best" and best["last"] == best["arrow"]
    told = best["explain"]
    assert told["steps"][0]["move"] == "3... " + told["title"] and told["steps"][0]["text"]
    assert 6 <= len(told["steps"]) <= 12 and "game move Nf6" in told["outcome"][-1], told
    back = api.show_best()
    assert not back["showing_best"] and back["badge"] == "Blunder" and not back["explain"]
    state = api.show(9999)
    assert state["capture"] and state["mate"]
    last = api.show_best()
    assert "already" in last["headline"] and "checkmate" in last["explain"]["outcome"][0], last
    assert state["index"] == 7
    assert state["detail"] == "Checkmate! White wins the game. This is the Scholar's Mate.", state["detail"]
    for i in range(8):
        assert api.show(i)["detail"]
    knight = chess.Board("4k3/8/3p4/8/8/5N2/8/4K3 w - - 0 1")
    assert hanging(chess.Board("4k3/8/3p4/4N3/8/8/8/4K3 b - - 0 1"), chess.E5)
    assert not hanging(knight, chess.F3)
    assert actions(chess.Board(), chess.Move.from_uci("g1f3")) == "develops the knight"
    assert actions(chess.Board(), chess.Move.from_uci("e2e4")) == "fights for the centre"
    for elo in ("", "abc", "99999", "²"):
        assert api.set_elo(elo)["review"]["grade"] == ["-", "-"]
    assert api.set_elo("1500")["review"]["grade"][0] in GRADES
    state = api.reset()
    assert state["review"] is None and state["players"] is None

    trade = chess.Board()
    for san in ("e4", "d5"):
        trade.push_san(san)
    assert "takes back" not in narrate(trade, trade.parse_san("exd5"))
    trade.push_san("exd5")
    assert "takes back" in narrate(trade, trade.parse_san("Qxd5"))
    def after_moves(*sans):
        board = chess.Board()
        for san in sans:
            board.push_san(san)
        return board

    assert opening_of(after_moves("e4", "e5", "Nf3", "Nc6", "Bc4")) == "Italian Game"
    assert opening_of(after_moves("e4", "c5")) == "Sicilian Defense"
    assert opening_of(chess.Board()) is None

    def does(fen, san):
        board = chess.Board(fen)
        return actions(board, board.parse_san(san)), mate_name(board, board.parse_san(san))

    for fen, san, words in (
            ("r3k3/8/8/1N6/8/8/8/4K3 w - - 0 1", "Nc7+", "forks the king and the rook"),
            ("4k3/8/2n5/8/8/8/8/4KB2 w - - 0 1", "Bb5", "pins the knight to the king"),
            ("4q3/8/8/4k3/8/8/8/R5K1 w - - 0 1", "Re1+", "skewers the king and the queen"),
            ("4k3/8/8/8/8/8/4B3/4RK2 w - - 0 1", "Bd3+", "discovered check"),
            ("4k3/8/8/8/8/8/4B3/4RK2 w - - 0 1", "Bb5+", "double check"),
            ("3q2k1/8/8/8/3N4/8/8/3R2K1 w - - 0 1", "Nb3", "discovered attack on the queen"),
            ("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1", "exd6", "en passant"),
            ("4k3/8/8/8/8/6P1/8/4KB2 w - - 0 1", "Bg2", "fianchettoes")):
        assert words in does(fen, san)[0], (san, does(fen, san))
    # a defended knight behind the queen is no prize for a rook
    assert "skewers" not in does("6k1/3p4/4n3/8/4q3/8/8/R5K1 w - - 0 1", "Re1")[0]
    # a knight that can simply be taken forks nothing
    assert "fork" not in does("r3k3/3q4/8/1N6/8/8/8/4K3 w - - 0 1", "Nc7+")[0]
    assert does("6k1/5ppp/8/8/8/8/8/R5K1 w - - 0 1", "Ra8#")[1] == "a back-rank mate"
    assert does("6rk/6pp/8/6N1/8/8/8/6K1 w - - 0 1", "Nf7#")[1] == "a smothered mate"
    fool = after_moves("f3", "e5", "g4")
    assert mate_name(fool, fool.parse_san("Qh4#")) == "the Fool's Mate"

    queen_out = chess.Board()
    for san in ("e4", "e5", "Bc4", "Nc6", "Qh5"):
        queen_out.push_san(san)
    assert "checkmate" in threat_of(engine, queen_out)
    assert threat_of(engine, chess.Board()) is None
    assert material(chess.Board(), chess.WHITE) == 0
    plain = api.show_best()  # outside a review it explains the current position
    assert plain["explain"]["steps"] and plain["arrow"] and not api.show_best()["explain"]
    assert isinstance(api.paste(), str)

    api.move(chess.E2, chess.E4)
    api.bot_move("Full", "1320")
    assert engine.protocol.config["UCI_LimitStrength"] and engine.protocol.config["UCI_Elo"] == 1320
    api.analyze()
    assert not engine.protocol.config["UCI_LimitStrength"]

    failure = []
    page = open_window(engine, hidden=True)

    def drive():
        try:
            check_page(page)
        except Exception as error:
            failure.append(error)
        finally:
            time.sleep(0.5)  # let the last replies reach the page before it goes away
            page._window.destroy()

    webview.start(drive)
    if failure:
        raise failure[0]


def main():
    if getattr(sys, "frozen", False):
        threading.Thread(target=remove_leftover, args=[Path(sys.executable)], daemon=True).start()
    path = find_engine()
    if not path:
        ctypes.windll.user32.MessageBoxW(
            0, "Stockfish not found. Keep the 'engine' folder next to this program.",
            "Chess Analyzer", 0x10)
        sys.exit(1)
    # Without the flag the windowed exe would pop up a console for Stockfish.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with chess.engine.SimpleEngine.popen_uci(path, creationflags=flags) as engine:
        if "--check" in sys.argv:
            return check(engine)
        open_window(engine)
        webview.start()


if __name__ == "__main__":
    main()
