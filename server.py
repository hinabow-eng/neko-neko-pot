import json
import math
import os
import re
import secrets
import string
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from flask import Flask, request, jsonify, send_from_directory, Response

try:
    import fcntl  # Linux / Mac（Renderはここ）。Windowsには無いので、その場合は下のthreading.Lockだけ使う
except ImportError:
    fcntl = None

# static_folder=None：このフォルダのファイルが勝手に公開されないようにする
app = Flask(__name__, static_folder=None)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 部屋データの保存先
DATA_FILE = os.environ.get(
    'NEKO_DATA_FILE',
    os.path.join(tempfile.gettempdir(), 'neko_rooms.json')
)
LOCK_FILE = DATA_FILE + '.lock'
_thread_lock = threading.Lock()

ROOM_ID_CHARS = string.ascii_letters + string.digits
ALLOWED_FISH_LIMITS = (1, 3, 5, 7, 10, 999)
ALLOWED_CAT_LIMITS = (10, 20, 30, 50, 999)
# お魚の上限の期間：1日 / 1週間 / 期間設定なし（リセットしない）
ALLOWED_FISH_PERIODS = ('day', 'week', 'total')


def _fish_period(value):
    return value if value in ALLOWED_FISH_PERIODS else 'day'

SECRET_CAT_LIMIT_CODE = '0518'


def _now():
    return datetime.now()


def _parse_time(value):
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return _now()


# ==========================================
# 利用ログ（RenderのLOGに出る。[ROOM] で検索）
# 管理コードと部屋IDの全体は記録しない
# ==========================================

JST = timezone(timedelta(hours=9))


def _clean(value):
    """改行を取り除き、長すぎる文字は切る。"""
    return ' '.join(str(value).split())[:100]


def write_log(room_id, message):
    try:
        now = datetime.now(JST).strftime('%m/%d %H:%M:%S')
        print(f'[ROOM] {now} 部屋={str(room_id)[:6]} {message}', flush=True)
    except Exception:
        pass  # ログの失敗でサイトを止めない


def log_room_summary(room_id, room, reason):
    """部屋や猫がまとめて消えるときに、残っていたコメントを記録する。"""
    info = room.get('info', {})
    cats = [c for c in room.get('cats', []) if isinstance(c, dict)]
    write_log(
        room_id,
        f'{reason} 名前「{_clean(info.get("name", ""))}」'
        f'テーマ「{_clean(info.get("theme", ""))}」コメント{len(cats)}件'
    )
    for cat in cats:
        write_log(
            room_id,
            f'　・「{_clean(cat.get("text", ""))}」いいね{_clean(cat.get("likes", 0))}'
        )


def log_cat_changes(room_id, old_cats, new_cats):
    """コメントの追加・削除・いいねの変化を記録する（移動だけなら何も出さない）。"""
    def by_id(cats):
        return {
            str(c['id']): c for c in cats
            if isinstance(c, dict) and c.get('id') is not None
        }

    old, new = by_id(old_cats), by_id(new_cats)

    for cat_id, cat in new.items():
        text = _clean(cat.get('text', ''))
        if cat_id not in old:
            write_log(room_id, f'コメント追加「{text}」')
        elif cat.get('likes', 0) != old[cat_id].get('likes', 0):
            write_log(room_id, f'いいね「{text}」計{_clean(cat.get("likes", 0))}')

    for cat_id, cat in old.items():
        if cat_id not in new:
            write_log(
                room_id,
                f'コメント削除「{_clean(cat.get("text", ""))}」'
                f'いいね{_clean(cat.get("likes", 0))}'
            )


def load_db(expired=None):
    """ファイルから全部屋を読み込む。48時間以上更新のない部屋は取り除く。"""
    try:
        with open(DATA_FILE, 'r', encoding='utf-8') as f:
            db = json.load(f)
    except (FileNotFoundError, ValueError):
        db = {}

    now = _now()
    for room_id in list(db.keys()):
        updated_at = _parse_time(db[room_id].get('updated_at', ''))
        if now - updated_at > timedelta(hours=48):
            if expired is not None:
                expired[room_id] = db[room_id]
            del db[room_id]

    return db


def save_db(db):
    """途中で壊れないように、一時ファイルに書いてから入れ替える。"""
    tmp_path = DATA_FILE + '.tmp.' + secrets.token_hex(4)

    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(db, f, ensure_ascii=False)

    os.replace(tmp_path, DATA_FILE)


@contextmanager
def locked_db():
    """読む → 変更する → 書く、を他のワーカーと同時にやらないようにする。"""
    with _thread_lock:
        lock = open(LOCK_FILE, 'a+')

        try:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)

            expired = {}
            db = load_db(expired)
            yield db
            save_db(db)

            # 保存できた後に記録する（同じ部屋が何度も出ないように）
            for room_id, room in expired.items():
                log_room_summary(room_id, room, '48時間更新がなく消えました')

        finally:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_UN)

            lock.close()


def generate_room_id(db):
    while True:
        length = secrets.choice(range(20, 31))
        room_id = ''.join(
            secrets.choice(ROOM_ID_CHARS)
            for _ in range(length)
        )

        if room_id not in db:
            return room_id


# サーバーが起動し直したことと、その時点で残っていた部屋の数を記録
write_log('------', f'サーバー起動（残っている部屋：{len(load_db())}）')


# ==========================================
# トップページ
# ==========================================

@app.route('/')
def index():
    room_id = request.args.get('room', '').strip()

    # 通常のTOPアクセスは従来どおり静的ファイル配信。
    if not room_id:
        return send_from_directory(BASE_DIR, 'index.html')

    # 部屋リンクでは、初回HTMLに公開用の部屋情報を埋め込む。
    # ブラウザ側の /api/room_info 追加通信をなくして初期表示を早める。
    try:
        db = load_db()
        room = db.get(room_id)
        if room:
            info = room.get('info', {})
            initial_info = {
                'exists': True,
                'name': info.get('name', ''),
                'theme': info.get('theme', ''),
                'color': info.get('color', 'yellow'),
                'fish_limit': info.get('fish_limit', 3),
                'fish_period': _fish_period(info.get('fish_period')),
                'max_cats': info.get('max_cats', 20),
                'cat_addition_disabled': bool(
                    info.get('cat_addition_disabled', False)
                )
            }
        else:
            initial_info = {'exists': False}

        html_path = os.path.join(BASE_DIR, 'index.html')
        with open(html_path, 'r', encoding='utf-8') as f:
            page = f.read()

        payload = json.dumps(initial_info, ensure_ascii=False)
        # script要素内への不正なHTML混入を防ぐ。
        payload = (payload.replace('&', '\\u0026')
                          .replace('<', '\\u003c')
                          .replace('>', '\\u003e'))

        placeholder = '<script id="room-bootstrap-data" type="application/json">null</script>'
        if placeholder not in page:
            # HTMLが古い場合でもページ自体は返し、JS側のAPIフォールバックを使う。
            response = Response(page, mimetype='text/html')
        else:
            page = page.replace(
                placeholder,
                '<script id="room-bootstrap-data" type="application/json">'
                + payload +
                '</script>',
                1
            )
            response = Response(page, mimetype='text/html')

        response.headers['Cache-Control'] = 'no-store'
        return response

    except Exception:
        # 一時的な読み込みエラー時は通常HTMLを返し、JS側のAPI経由で復旧を試みる。
        return send_from_directory(BASE_DIR, 'index.html')


# ==========================================
# サイトのアイコン（ファビコン）
# Google検索結果やブラウザのタブに出るアイコン。
# 決まったファイルだけを配信し、ほかのファイルは公開しない。
# ==========================================

SITE_ICONS = {
    'favicon.ico': 'image/x-icon',
    'icon-192.png': 'image/png',
    'apple-touch-icon.png': 'image/png',
}


@app.route('/<any("favicon.ico", "icon-192.png", "apple-touch-icon.png"):filename>')
def serve_site_icon(filename):
    # URLは変えず、1日ブラウザに保存（差し替えても1日で反映される）
    return send_from_directory(
        BASE_DIR, filename,
        mimetype=SITE_ICONS[filename],
        max_age=60 * 60 * 24
    )


# ==========================================
# 猫画像の配信
# neko_iconフォルダ内の画像を表示する
# ==========================================

@app.route('/neko_icon/<path:filename>')
def serve_neko_icon(filename):
    icon_dir = os.path.join(BASE_DIR, 'neko_icon')
    # 猫画像は7日間ブラウザに保存。期間中はサーバーに確認せず、すぐ表示される
    return send_from_directory(icon_dir, filename, max_age=60 * 60 * 24 * 7)





# ==========================================
# 部屋情報の取得
# ==========================================

@app.route('/api/room_info')
def get_room_info():
    room_id = request.args.get('room', '')
    db = load_db()

    if room_id in db:
        info = db[room_id]['info']

        return jsonify({
            'exists': True,
            'name': info['name'],
            'theme': info['theme'],
            'color': info['color'],
            'fish_limit': info.get('fish_limit', 3),
            'fish_period': _fish_period(info.get('fish_period')),
            'max_cats': info.get('max_cats', 20),
            'cat_addition_disabled': bool(
                info.get('cat_addition_disabled', False)
            )
        })

    return jsonify({'exists': False})


# ==========================================
# 管理コードの確認
# ==========================================

@app.route('/api/verify_code')
def verify_code():
    room_id = request.args.get('room', '')
    code = str(request.args.get('code', ''))

    db = load_db()

    if room_id not in db:
        return jsonify({'valid': False}), 404

    valid = secrets.compare_digest(
        str(db[room_id]['info'].get('code', '')),
        code
    )

    return jsonify({'valid': valid})


# ==========================================
# 部屋の作成
# ==========================================

@app.route('/api/create_room', methods=['POST'])
def create_room():
    data = request.get_json(silent=True)

    if not data or not data.get('code'):
        return jsonify({
            'status': 'error',
            'message': '入力項目が不足しています'
        }), 400

    # TOPでは部屋名を入力しないため、未指定時は既定名を設定する。
    room_name = str(data.get('name', '')).strip()[:20] or '猫の散歩道'

    if not re.fullmatch(r'\d{4}', str(data.get('code', ''))):
        return jsonify({
            'status': 'error',
            'message': '管理コードは4桁の数字で入力してください'
        }), 400

    try:
        fish_limit = int(data.get('fish_limit', 3))
    except (TypeError, ValueError):
        fish_limit = 3

    if fish_limit not in ALLOWED_FISH_LIMITS:
        fish_limit = 3

    with locked_db() as db:
        room_id = generate_room_id(db)

        db[room_id] = {
            'info': {
                'name': room_name,
                'theme': data.get('theme', 'みんなの散歩道'),
                'code': str(data['code']),
                'color': data.get('color', 'yellow'),
                'fish_limit': fish_limit,
                'fish_period': 'day',
                'max_cats': 20,
                'cat_addition_disabled': False
            },
            'cats': [],
            'clear_version': 0,
            'free_positions': [],
            'updated_at': _now().isoformat()
        }

    write_log(
        room_id,
        f'部屋ができました 名前「{_clean(room_name)}」'
        f'テーマ「{_clean(data.get("theme", "みんなの散歩道"))}」'
    )

    return jsonify({
        'status': 'ok',
        'room_id': room_id
    })


# ==========================================
# 猫データの取得
# ==========================================

@app.route('/data.json')
def get_data_json():
    room_id = request.args.get('room', '')
    db = load_db()

    if room_id in db:
        response = jsonify(db[room_id].get('cats', []))
        response.headers['X-Clear-Version'] = str(
            db[room_id].get('clear_version', 0)
        )
        response.headers['Cache-Control'] = 'no-store'
        return response

    response = jsonify([])
    response.headers['X-Clear-Version'] = '0'
    response.headers['Cache-Control'] = 'no-store'

    return response


# ==========================================
# 猫データの保存
# ==========================================

@app.route('/save', methods=['POST'])
def save_data():
    room_id = request.args.get('room', '')
    data = request.get_json(silent=True)

    if data is None:
        return jsonify({'status': 'error'}), 400

    with locked_db() as db:
        if room_id in db:
            room = db[room_id]
            existing = room.get('cats', [])

            try:
                client_clear_version = int(
                    request.headers.get('X-Clear-Version', '-1')
                )
            except (TypeError, ValueError):
                client_clear_version = -1

            server_clear_version = int(
                room.get('clear_version', 0)
            )

            if client_clear_version != server_clear_version:
                return jsonify({
                    'status': 'stale',
                    'message': '部屋の猫一覧が更新されています',
                    'clear_version': server_clear_version
                }), 409

            if not isinstance(data, list):
                return jsonify({
                    'status': 'error',
                    'message': '猫データの形式が正しくありません'
                }), 400

            old_ids = {
                str(cat.get('id'))
                for cat in existing
                if isinstance(cat, dict) and cat.get('id') is not None
            }

            new_ids = {
                str(cat.get('id'))
                for cat in data
                if isinstance(cat, dict) and cat.get('id') is not None
            }

            if (
                room.get('info', {}).get('cat_addition_disabled', False)
                and not new_ids.issubset(old_ids)
            ):
                return jsonify({
                    'status': 'error',
                    'message': 'この部屋では猫の追加が禁止されています'
                }), 403

            # いなくなった猫の座標を空き場所として保存し、
            # 新しい猫に優先的に再利用する。
            free_positions = room.setdefault('free_positions', [])

            removed = [
                cat for cat in existing
                if isinstance(cat, dict)
                and cat.get('id') is not None
                and str(cat.get('id')) not in new_ids
            ]

            for cat in removed:
                x, y = cat.get('x'), cat.get('y')

                if (
                    isinstance(x, (int, float))
                    and isinstance(y, (int, float))
                    and math.isfinite(x)
                    and math.isfinite(y)
                ):
                    free_positions.append({
                        'x': float(x),
                        'y': float(y)
                    })

            free_positions[:] = free_positions[-200:]

            saved_cats = [
                dict(cat) if isinstance(cat, dict) else cat
                for cat in data
            ]

            for cat in saved_cats:
                if not isinstance(cat, dict):
                    continue

                cat_id = cat.get('id')

                if (
                    cat_id is not None
                    and str(cat_id) not in old_ids
                    and free_positions
                ):
                    position = free_positions.pop(0)
                    cat['x'] = position['x']
                    cat['y'] = position['y']

            log_cat_changes(room_id, existing, saved_cats)
            room['cats'] = saved_cats
            room['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'clear_version': server_clear_version,
                'cats': saved_cats
            })

    return jsonify({'status': 'error'}), 400


# ==========================================
# 部屋の管理操作
# ==========================================

@app.route('/api/room_action', methods=['POST'])
def room_action():
    data = request.get_json(silent=True) or {}

    room_id = data.get('room')
    action = data.get('action')
    code = str(data.get('code', ''))

    with locked_db() as db:
        if room_id not in db:
            return jsonify({
                'status': 'error',
                'message': '部屋が存在しません'
            }), 404

        room_info = db[room_id]['info']

        # 通常操作は部屋ごとの管理コードで照合。
        # 猫の最大表示数変更だけは、裏設定コード「0518」でも許可する。
        valid_code = room_info['code'] == code

        if action == 'change_max_cats' and code == SECRET_CAT_LIMIT_CODE:
            valid_code = True

        if not valid_code:
            return jsonify({
                'status': 'error',
                'message': '管理コードが正しくありません'
            }), 403

        # ----------------------------------
        # 部屋の削除
        # ----------------------------------

        if action == 'delete':
            log_room_summary(room_id, db[room_id], '部屋が解散されました')
            del db[room_id]

            return jsonify({
                'status': 'ok',
                'action': 'delete'
            })

        # ----------------------------------
        # お魚の上限数・期間の変更（1〜999、999は無制限）
        # ----------------------------------

        elif action == 'change_fish_limit':
            try:
                new_limit = int(data.get('fish_limit'))
            except (TypeError, ValueError):
                return jsonify({
                    'status': 'error',
                    'message': 'お魚の上限数は1〜999の整数で入力してください'
                }), 400

            if new_limit < 1 or new_limit > 999:
                return jsonify({
                    'status': 'error',
                    'message': 'お魚の上限数は1〜999で指定してください'
                }), 400

            new_period = data.get(
                'fish_period',
                _fish_period(room_info.get('fish_period'))
            )
            if new_period not in ALLOWED_FISH_PERIODS:
                return jsonify({
                    'status': 'error',
                    'message': '期間の指定が正しくありません'
                }), 400

            room_info['fish_limit'] = new_limit
            room_info['fish_period'] = new_period
            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': 'change_fish_limit',
                'fish_limit': new_limit,
                'fish_period': new_period
            })

        # ----------------------------------
        # 猫の追加禁止設定
        # ----------------------------------

        elif action == 'change_cat_addition':
            disabled = bool(data.get('disabled', False))

            room_info['cat_addition_disabled'] = disabled
            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': action,
                'cat_addition_disabled': disabled
            })

        # ----------------------------------
        # 猫を全て削除
        # ----------------------------------

        elif action == 'clear_cats':
            room = db[room_id]
            log_room_summary(room_id, room, '猫が解散されました')
            free_positions = room.setdefault('free_positions', [])

            for cat in room.get('cats', []):
                if isinstance(cat, dict):
                    x, y = cat.get('x'), cat.get('y')

                    if (
                        isinstance(x, (int, float))
                        and isinstance(y, (int, float))
                        and math.isfinite(x)
                        and math.isfinite(y)
                    ):
                        free_positions.append({
                            'x': float(x),
                            'y': float(y)
                        })

            free_positions[:] = free_positions[-200:]

            room['cats'] = []
            room['clear_version'] = int(
                room.get('clear_version', 0)
            ) + 1

            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': 'clear_cats',
                'clear_version': db[room_id]['clear_version']
            })

        # ----------------------------------
        # 部屋のテーマ変更
        # ----------------------------------

        elif action == 'change_theme':
            new_theme = str(
                data.get('new_theme', '')
            ).strip()[:30]

            # テーマを変える前の内容も残しておく
            log_room_summary(room_id, db[room_id], 'テーマ変更の前')
            write_log(room_id, f'テーマを「{_clean(new_theme)}」に変更')
            room_info['theme'] = new_theme
            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': 'change_theme',
                'new_theme': new_theme
            })

        # ----------------------------------
        # 部屋の名前変更
        # ----------------------------------

        elif action == 'change_name':
            new_name = str(data.get('new_name', '')).strip()[:20]
            if not new_name:
                new_name = '猫の散歩道'

            write_log(room_id, f'名前を「{_clean(new_name)}」に変更')
            room_info['name'] = new_name
            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': 'change_name',
                'new_name': new_name
            })

        # ----------------------------------
        # 猫の最大表示数変更
        # ----------------------------------

        elif action == 'change_max_cats':
            try:
                new_limit = int(data.get('max_cats', 20))
            except (TypeError, ValueError):
                return jsonify({
                    'status': 'error',
                    'message': '上限数の指定が正しくありません'
                }), 400

            if new_limit not in ALLOWED_CAT_LIMITS:
                return jsonify({
                    'status': 'error',
                    'message': '指定できる上限数ではありません'
                }), 400

            room_info['max_cats'] = new_limit
            db[room_id]['updated_at'] = _now().isoformat()

            return jsonify({
                'status': 'ok',
                'action': 'change_max_cats',
                'max_cats': new_limit
            })

    return jsonify({
        'status': 'error',
        'message': '無効な操作です'
    }), 400


# ==========================================
# サーバー起動
# ==========================================

if __name__ == '__main__':
    app.run(
        host='0.0.0.0',
        port=5000,
        debug=True
    )
