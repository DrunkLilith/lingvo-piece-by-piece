import json
import os
import random
import time

import requests
from flask import Flask, redirect, render_template, request, session, url_for

from data import db_session
from data.animals import Animal
from data.ModeOne import ModeOne
from data.ModeTwo import ModeTwo

# официальный адрес рудзынг.рф
HOST = "https://xn--c1abjyms2d.xn--p1ai:9000"
SERVER_URI = "https://xn--c1abjyms2d.xn--p1ai:9001/api"
API_TIMEOUT = 10

# Порядок уровней в меню выбора (описание для учителя — только в комментариях, игроку не показывается):
# Картинки (mode=1):  3 — корова, 1 — овца, 5 — кошка, 6 — орёл
# Геометрия (mode=2): 2 — птица (цыплёнок), 4 — заяц
MODE_TITLES = {
    1: "Картинки",
    2: "Геометрия",
}
LEVEL_ORDER = {
    1: [3, 1, 5, 6],
    2: [2, 4],
}
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_asset_filename(subdir, filename):
    """Подобрать точное имя файла с учётом регистра на Linux/Docker."""
    if not filename:
        return filename
    folder = os.path.join(BASE_DIR, "static", "img", subdir)
    if os.path.exists(os.path.join(folder, filename)):
        return filename
    lower_target = filename.lower()
    try:
        for entry in os.listdir(folder):
            if entry.lower() == lower_target:
                return entry
    except OSError:
        pass
    return filename


def _normalize_ossetian(text):
    """Привести ответ к единому виду (принимаются æ, ӕ и 'ае' согласно правилам)."""
    if not text:
        return ""
    return (
        text.lower()
        .strip()
        .replace("\u00e6", "ае")
        .replace("\u04d5", "ае")
    )


def get_levels_menu():
    """Сформировать меню уровней, сгруппированное по категориям 'Картинки' и 'Геометрия'."""
    session_db = db_session.create_session()
    try:
        animals = session_db.query(Animal).all()
        mode1_ids = {row[0] for row in session_db.query(ModeOne.id_animal).distinct().all()}
        mode2_ids = {row[0] for row in session_db.query(ModeTwo.id_animal).distinct().all()}
    finally:
        session_db.close()

    by_mode = {1: [], 2: []}
    for animal in animals:
        try:
            mode = int(animal.mode)
        except (TypeError, ValueError):
            continue
        if mode == 1 and animal.id in mode1_ids:
            by_mode[1].append(animal)
        elif mode == 2 and animal.id in mode2_ids:
            by_mode[2].append(animal)

    completed = set(session.get("completed_levels") or [])
    sections = []
    for mode in (1, 2):
        order = LEVEL_ORDER.get(mode, [])
        order_index = {aid: idx for idx, aid in enumerate(order)}
        sorted_animals = sorted(
            by_mode[mode],
            key=lambda a: (order_index.get(a.id, len(order) + a.id), a.id),
        )
        levels = []
        for idx, animal in enumerate(sorted_animals, start=1):
            levels.append(
                {
                    "id": animal.id,
                    "mode": mode,
                    "number": idx,
                    "title": f"Загадка {idx}",
                    "completed": animal.id in completed,
                }
            )
        sections.append(
            {
                "mode": mode,
                "title": MODE_TITLES[mode],
                "levels": levels,
            }
        )
    return sections


def find_level_info(animal_id):
    """Найти описание уровня в меню по ID животного."""
    for section in get_levels_menu():
        for level in section["levels"]:
            if level["id"] == animal_id:
                return section["title"], level
    return None, None


# получение адреса сервера, который запустил игру
def get_api_url():
    env_url = os.environ.get("LINGVO_API_URL")
    if env_url:
        return env_url.rstrip("/")
    host = request.host.split(":")[0]
    return f"{request.scheme}://{host}:9001/api"


def get_portal_url():
    env_url = os.environ.get("PORTAL_URL")
    if env_url:
        return env_url.rstrip("/")
    host = request.host.split(":")[0]
    return f"{request.scheme}://{host}:9000"


def _load_json_list(key):
    raw = session.get(key, "[]")
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def user_info(response):
    """Извлечь информацию о пользователе из ответа портала API 2.0."""
    if response.status_code != 200:
        return None

    try:
        data = response.json()
    except ValueError:
        return None

    if not isinstance(data, dict) or not data:
        return None

    # сохранить обновлённый sessionId, если портал вернул его (например, после /account/login)
    if "sessionId" in data and data["sessionId"]:
        session["session_id"] = str(data["sessionId"])

    if "userId" in data:
        user = {
            "userId": data.get("userId"),
            "name": data.get("name", ""),
            "points": data.get("points", 0),
        }
        session["portal_user"] = user
        return user

    return None


def fetch_user_info():
    """Получить актуальные данные игрока из портала по текущей игровой сессии."""
    session_id = session.get("session_id")
    if not session_id:
        session.pop("portal_user", None)
        return None

    api_url = session.get("api_url") or get_api_url()
    try:
        response = requests.get(
            f"{api_url}/sessions/{session_id}",
            timeout=API_TIMEOUT,
        )
    except requests.RequestException as exc:
        print(f"[API] Не удалось получить данные сессии {session_id}: {exc}")
        return session.get("portal_user")

    user = user_info(response)
    if user is None:
        session.pop("portal_user", None)
    return user


def send_points(mission_id, points, delta_time_ms):
    """Начислить баллы авторизованному пользователю через API 2.0."""
    session_id = session.get("session_id")
    if not session_id:
        return False, "Игра запущена без сессии портала — баллы не начислены."

    api_url = session.get("api_url") or get_api_url()
    try:
        response = requests.post(
            f"{api_url}/sessions/{session_id}/points",
            json={
                "missionId": int(mission_id),
                "points": int(points),
                "deltaTime": int(delta_time_ms),
            },
            timeout=API_TIMEOUT,
        )
    except requests.RequestException as exc:
        print(f"[API] Ошибка отправки баллов для сессии {session_id}: {exc}")
        return False, "Не удалось связаться с порталом для начисления баллов."

    if response.status_code == 200:
        return True, f"Начислено +{int(points)} баллов!"
    if response.status_code == 403:
        return False, "Вы не авторизованы — баллы не начислены. Войдите, чтобы сохранять результаты."
    if response.status_code == 404:
        return False, "Игровая сессия не найдена или устарела — перезапустите игру с портала."

    print(f"[API] Ошибка начисления баллов ({response.status_code}): {response.text}")
    return False, f"Ошибка начисления баллов ({response.status_code})."


class Task:
    def reset(self):
        session["current_question"] = 0
        session["count_wrong_answer"] = 0
        session["mode_value"] = 0
        session["user_points_mode1"] = 105
        session["user_points_mode2"] = 105
        session["current_hint"] = 0
        session["btn_hint_text"] = "Подсказка"
        session["hint_text"] = ""
        session["lst_tasks"] = json.dumps([])
        session["lst_imgs"] = json.dumps([])
        session["level_completed"] = False

    def get_random_id(self):
        mode_value = session.get("mode_value", 1)
        if mode_value in [1, 2]:
            session_db = db_session.create_session()
            query = session_db.query(Animal.id).filter(Animal.mode == mode_value).all()
            session_db.close()
            ides = [animal.id for animal in query]
            if ides:
                random_id = random.choice(ides)
                session["random_id"] = random_id

    def get_tasks_by_random_id(self):
        mode_value = session.get("mode_value", 1)
        random_id = session.get("random_id", 1)

        if mode_value == 1:
            session_db = db_session.create_session()
            query_tasks = (
                session_db.query(ModeOne).filter(ModeOne.id_animal == random_id).all()
            )
            session_db.close()

            lst_tasks = []
            for i_task in query_tasks:
                lst_task = [
                    i_task.tasks,
                    i_task.answers,
                    _resolve_asset_filename("mode1", i_task.png),
                ]
                lst_tasks.append(lst_task)
            random.shuffle(lst_tasks)
            session["lst_tasks"] = json.dumps(lst_tasks)

        elif mode_value == 2:
            session_db = db_session.create_session()
            query_task = (
                session_db.query(ModeTwo).filter(ModeTwo.id_animal == random_id).all()
            )
            session_db.close()

            lst_tasks = []
            for i_task in query_task:
                lst_task = [
                    i_task.mp3,
                    _resolve_asset_filename("mode2", i_task.png),
                    i_task.answer[0],
                ]
                lst_tasks.append(lst_task)
            random.shuffle(lst_tasks)
            session["lst_tasks"] = json.dumps(lst_tasks)

    def get_name_animal(self):
        session_db = db_session.create_session()

        random_id = session.get("random_id", 1)
        name_animal = (
            session_db.query(Animal.oset_name).filter(Animal.id == random_id).first()
        )
        session_db.close()
        session["name_animal"] = name_animal[0]

    def texts_by_level(self):
        mode_value = session.get("mode_value", 1)
        current_question = session.get("current_question", 0)
        lst_tasks = _load_json_list("lst_tasks")

        if current_question < len(lst_tasks):
            if mode_value == 1:
                list_random_wrong_words = []
                while len(list_random_wrong_words) < 3:
                    random_index = random.choice(range(len(lst_tasks)))
                    if (
                        random_index != current_question
                        and random_index not in list_random_wrong_words
                    ):
                        list_random_wrong_words.append(random_index)
                list_button_text_mode1 = [
                    lst_tasks[current_question][1],
                    lst_tasks[list_random_wrong_words[0]][1],
                    lst_tasks[list_random_wrong_words[1]][1],
                    lst_tasks[list_random_wrong_words[2]][1],
                ]
                random.shuffle(list_button_text_mode1)
                session["list_button_text_mode1"] = json.dumps(list_button_text_mode1)
            elif mode_value == 2:
                random_id = session.get("random_id")
                session_db = db_session.create_session()

                query = session_db.query(Animal.shape_used).filter(
                    Animal.id == random_id
                )
                list_button_img_mode2 = [animal[0] for animal in query.all()][0].split(
                    ", "
                )
                session_db.close()

                session["list_button_img_mode2"] = json.dumps(list_button_img_mode2)
                session["audio"] = lst_tasks[current_question][0]

    def restart_level(self):
        session["current_question"] = 0
        session["lst_imgs"] = json.dumps([])

    def update_level(self):
        session["user_points_mode1"] = 105
        session["user_points_mode2"] = 105
        session["count_wrong_answer"] = 0

        session["btn_hint_text"] = "Подсказка"
        session["hint_text"] = ""

        session["current_hint"] = 0
        session["level_started_at"] = time.time()
        session["level_completed"] = False

        self.restart_level()
        self.texts_by_level()

    def get_all_from_task(self):
        self.get_random_id()
        self.get_tasks_by_random_id()
        self.get_name_animal()

    def load_level(self, animal_id, mode_value, level_label=""):
        session["mode_value"] = int(mode_value)
        session["random_id"] = int(animal_id)
        session["level_label"] = level_label
        self.get_tasks_by_random_id()
        self.get_name_animal()
        self.update_level()

    def check_answer_animal(self, user_input):
        name_animal = session.get("name_animal")
        mode_value = session.get("mode_value")
        if user_input is None or name_animal is None:
            return False
        if _normalize_ossetian(user_input) == _normalize_ossetian(name_animal):
            points_key = "user_points_mode1" if mode_value == 1 else "user_points_mode2"
            points = max(0, int(session.get(points_key, 0) or 0))
            if not session.get("level_completed"):
                mission_id = int(session.get("random_id") or mode_value or 1)
                started_at = session.get("level_started_at")
                delta_time_ms = (
                    max(0, int((time.time() - started_at) * 1000))
                    if started_at
                    else 0
                )
                credited, message = send_points(mission_id, points, delta_time_ms)
                session["level_completed"] = True
                completed_levels = list(session.get("completed_levels") or [])
                if mission_id not in completed_levels:
                    completed_levels.append(mission_id)
                    session["completed_levels"] = completed_levels
                session["last_award"] = {
                    "credited": credited,
                    "points": points,
                    "message": message,
                    "animal": name_animal,
                    "level_label": session.get("level_label", ""),
                }
            return True
        return False


def create_app():
    app = Flask(__name__)

    app.json.ensure_ascii = False
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "yandexlyceum_secret_key")
    app.config["SESSION_COOKIE_NAME"] = os.environ.get(
        "GAME_COOKIE_NAME", "piece_by_piece_session"
    )
    db_session.global_init("db/DataBase.db")

    return app


app = create_app()
task = Task()


@app.context_processor
def inject_portal_context():
    return {
        "portal_user": session.get("portal_user"),
        "portal_url": session.get("portal_url") or get_portal_url(),
        "has_portal_session": bool(session.get("session_id")),
    }


# запуск игры сервером, сохранение данных для связи с ним
@app.route("/start")
def start():
    global SERVER_URI, HOST
    SERVER_URI = get_api_url()
    HOST = get_portal_url()
    session["api_url"] = SERVER_URI
    session["portal_url"] = HOST

    # Игра вызывается строкой {GameUrl}/start?sessionId={sessionId}
    session_id = request.args.get("sessionId")
    if session_id:
        session["session_id"] = session_id
    else:
        session.pop("session_id", None)

    session.pop("portal_user", None)
    fetch_user_info()
    return redirect(url_for("index"))


@app.route("/")
@app.route("/index")
def index():
    if request.args.get("sessionId"):
        return redirect(url_for("start", sessionId=request.args.get("sessionId")))
    task.reset()
    fetch_user_info()
    return render_template("main_window_piece_by_piece.html")


# авторизация пользователя через API портала
@app.route("/login", methods=["GET", "POST"])
def login():
    session_id = session.get("session_id")
    portal_url = session.get("portal_url") or get_portal_url()
    api_url = session.get("api_url") or get_api_url()

    if request.method == "GET":
        return render_template(
            "login.html",
            error=None,
            has_session=bool(session_id),
            portal_url=portal_url,
        )

    if not session_id:
        return render_template(
            "login.html",
            error="Игровая сессия не найдена. Запустите игру со страницы портала.",
            has_session=False,
            portal_url=portal_url,
        )

    login_value = (request.form.get("login") or "").strip()
    password_value = request.form.get("password") or ""

    try:
        response = requests.post(
            f"{api_url}/account/login",
            json={
                "sessionId": session_id,
                "login": login_value,
                "password": password_value,
            },
            timeout=API_TIMEOUT,
        )
    except requests.RequestException as exc:
        print(f"[API] Ошибка входа для сессии {session_id}: {exc}")
        return render_template(
            "login.html",
            error="Портал временно недоступен. Попробуйте ещё раз позже.",
            has_session=True,
            portal_url=portal_url,
        )

    user = user_info(response)
    if user:
        return redirect(url_for("index"))

    if response.status_code == 409:
        error_msg = "Эта игровая сессия уже привязана к другому пользователю."
    elif response.status_code == 404:
        error_msg = "Игровая сессия устарела. Перезапустите игру с портала."
    elif response.status_code == 429:
        error_msg = "Слишком много попыток входа. Подождите минуту и попробуйте снова."
    else:
        error_msg = "Такого пользователя нет или неверный пароль."

    return render_template(
        "login.html",
        error=error_msg,
        has_session=True,
        portal_url=portal_url,
    )


@app.route("/rules")
def rules():
    return render_template("rules.html")


@app.route("/select_level", methods=["GET", "POST"])
def select_level():
    if request.method == "POST":
        raw_animal_id = request.form.get("animal_id")
        if raw_animal_id and raw_animal_id.isdigit():
            animal_id = int(raw_animal_id)
            section_title, level = find_level_info(animal_id)
            if level is not None:
                label = f"{section_title} — {level['title']}"
                task.load_level(animal_id, level["mode"], level_label=label)
                return redirect(
                    url_for("mode_one" if level["mode"] == 1 else "mode_two")
                )

        selected_mode = request.form.get("btn")
        if selected_mode in ("1", "2"):
            mode_num = int(selected_mode)
            sections = get_levels_menu()
            target_section = next((s for s in sections if s["mode"] == mode_num), None)
            if target_section and target_section["levels"]:
                first_level = target_section["levels"][0]
                label = f"{target_section['title']} — {first_level['title']}"
                task.load_level(first_level["id"], mode_num, level_label=label)
                return redirect(url_for("mode_one" if mode_num == 1 else "mode_two"))

    portal_user = fetch_user_info()
    last_award = session.pop("last_award", None)
    return render_template(
        "select_level.html",
        user_points=portal_user["points"] if portal_user else "",
        last_award=last_award,
        sections=get_levels_menu(),
    )


@app.route("/mode_one", methods=["GET", "POST"])
def mode_one():
    current_question = session.get("current_question")
    if current_question is None:
        return redirect(url_for("select_level"))

    lst_tasks = _load_json_list("lst_tasks")
    lst_imgs = _load_json_list("lst_imgs")
    count_wrong_answer = session.get("count_wrong_answer", 0)
    name_animal = session.get("name_animal", "")
    user_points_mode1 = session.get("user_points_mode1", 105)
    current_hint = session.get("current_hint", 0)
    list_button_text_mode1 = _load_json_list("list_button_text_mode1")
    question = lst_tasks[current_question][0] if current_question < len(lst_tasks) else ""

    hint_text = session.get("hint_text", "")
    btn_hint_text = session.get("btn_hint_text", "Подсказка")

    if request.method == "POST":
        selected_answer = request.form.get("btn")
        btn_hint = request.form.get("hint")

        if btn_hint is not None:
            current_hint = session.get("current_hint", 0) + 1
            session["current_hint"] = current_hint
            btn_hint_text = "Подсказка"
            hint_text = ""
            if current_hint == 1:
                hint_text = f"Букв в слове: {len(str(name_animal))}"
                user_points_mode1 -= 10
                btn_hint_text = "Подсказка"
            elif current_hint == 2:
                hint_text = f"Первая буква: {name_animal[0]}" if name_animal else ""
                user_points_mode1 -= 10
                btn_hint_text = "Сдаюсь"
            elif current_hint >= 3:
                hint_text = f"Правильный ответ: {name_animal}"
                user_points_mode1 = 0
            if user_points_mode1 < 0:
                user_points_mode1 = 0

            session["hint_text"] = hint_text
            session["user_points_mode1"] = user_points_mode1
            session["btn_hint_text"] = btn_hint_text

            return render_template(
                "mode_one.html",
                question=question,
                btn_texts=list_button_text_mode1,
                file_imgs=lst_imgs,
                user_points=user_points_mode1,
                correct_question=current_question,
                len_lst_tasks=len(lst_tasks),
                name_animal=name_animal,
                curent_hint=current_hint,
                hint_text=hint_text,
                btn_hint_text=btn_hint_text,
                level_label=session.get("level_label", ""),
            )

        if current_question == len(lst_tasks):
            user_input = request.form.get("animal")
            flag_animal = task.check_answer_animal(user_input)
            if flag_animal:
                return redirect(url_for("select_level"))
            else:
                user_points_mode1 -= 5
                if user_points_mode1 < 0:
                    user_points_mode1 = 0
                session["user_points_mode1"] = user_points_mode1

        elif (selected_answer or "").strip() == (lst_tasks[current_question][1] or "").strip():
            current_question += 1
            lst_imgs.append(lst_tasks[current_question - 1][2])
            session["lst_imgs"] = json.dumps(lst_imgs)
            count_wrong_answer = 0
            session["count_wrong_answer"] = count_wrong_answer
            session["current_question"] = current_question
            task.texts_by_level()

        else:
            count_wrong_answer += 1
            user_points_mode1 -= 5
            session["count_wrong_answer"] = count_wrong_answer
            if count_wrong_answer == 2:
                user_points_mode1 -= 5
                count_wrong_answer = 0
                session["user_points_mode1"] = user_points_mode1
                session["count_wrong_answer"] = count_wrong_answer
                task.restart_level()
                task.texts_by_level()
                current_question = session.get("current_question", 0)
                lst_imgs = _load_json_list("lst_imgs")
            if user_points_mode1 < 0:
                user_points_mode1 = 0
            session["user_points_mode1"] = user_points_mode1

        list_button_text_mode1 = _load_json_list("list_button_text_mode1")
        question = lst_tasks[current_question][0] if current_question < len(lst_tasks) else ""

    if request.method == "GET":
        user_input = request.args.get("animal")

        if user_input is not None:
            flag_animal = task.check_answer_animal(user_input)
            if flag_animal:
                return redirect(url_for("select_level"))
            else:
                user_points_mode1 -= 5
                if user_points_mode1 < 0:
                    user_points_mode1 = 0
                session["user_points_mode1"] = user_points_mode1
        else:
            user_points_mode1 -= 5
            if user_points_mode1 < 0:
                user_points_mode1 = 0
            session["user_points_mode1"] = user_points_mode1

    question = lst_tasks[current_question][0] if current_question < len(lst_tasks) else ""
    return render_template(
        "mode_one.html",
        question=question,
        btn_texts=list_button_text_mode1,
        file_imgs=lst_imgs,
        user_points=user_points_mode1,
        correct_question=current_question,
        len_lst_tasks=len(lst_tasks),
        name_animal=name_animal,
        curent_hint=current_hint,
        hint_text=hint_text,
        btn_hint_text=btn_hint_text,
        level_label=session.get("level_label", ""),
    )


@app.route("/mode_two", methods=["GET", "POST"])
def mode_two():
    current_question = session.get("current_question")
    if current_question is None:
        return redirect(url_for("select_level"))

    lst_tasks = _load_json_list("lst_tasks")
    lst_imgs = _load_json_list("lst_imgs")
    user_points_mode2 = session.get("user_points_mode2", 105)
    count_wrong_answer = session.get("count_wrong_answer", 0)
    name_animal = session.get("name_animal", "")

    if request.method == "POST":
        selected_answer = request.form.get("btn")
        btn_hint = request.form.get("hint")

        if btn_hint is not None:
            current_hint = session.get("current_hint", 0) + 1
            session["current_hint"] = current_hint
            btn_hint_text = "Подсказка"
            hint_text = ""

            if current_hint == 1:
                hint_text = f"Букв в слове: {len(str(name_animal))}"
                user_points_mode2 -= 10
                btn_hint_text = "Подсказка"
            elif current_hint == 2:
                hint_text = f"Первая буква: {name_animal[0]}" if name_animal else ""
                user_points_mode2 -= 10
                btn_hint_text = "Сдаюсь"
            elif current_hint >= 3:
                hint_text = f"Правильный ответ: {name_animal}"
                user_points_mode2 = 0
            if user_points_mode2 < 0:
                user_points_mode2 = 0

            session["hint_text"] = hint_text
            session["user_points_mode2"] = user_points_mode2
            session["btn_hint_text"] = btn_hint_text

            list_button_img_mode2 = _load_json_list("list_button_img_mode2")
            audio = session.get("audio", "")
            return render_template(
                "mode_two.html",
                question="Послушай диктора и выбери названную им фигуру",
                btn_imges=list_button_img_mode2,
                file_imgs=lst_imgs,
                user_points=user_points_mode2,
                correct_audio=audio,
                correct_question=current_question,
                len_lst_tasks=len(lst_tasks),
                name_animal=name_animal,
                curent_hint=current_hint,
                hint_text=hint_text,
                btn_hint_text=btn_hint_text,
                level_label=session.get("level_label", ""),
            )

        if current_question == len(lst_tasks):
            user_input = request.form.get("animal")
            flag_animal = task.check_answer_animal(user_input)
            if flag_animal:
                return redirect(url_for("select_level"))
            else:
                user_points_mode2 -= 5
                if user_points_mode2 < 0:
                    user_points_mode2 = 0
                session["user_points_mode2"] = user_points_mode2

        elif selected_answer == lst_tasks[current_question][2]:
            current_question += 1
            lst_imgs.append(lst_tasks[current_question - 1][1])
            session["lst_imgs"] = json.dumps(lst_imgs)
            count_wrong_answer = 0
            session["count_wrong_answer"] = count_wrong_answer
            session["current_question"] = current_question

            task.texts_by_level()

        else:
            count_wrong_answer += 1
            user_points_mode2 -= 5
            session["count_wrong_answer"] = count_wrong_answer
            if count_wrong_answer == 2:
                user_points_mode2 -= 5
                count_wrong_answer = 0
                session["user_points_mode2"] = user_points_mode2
                session["count_wrong_answer"] = count_wrong_answer
                task.restart_level()
                task.texts_by_level()
                current_question = session.get("current_question", 0)
                lst_imgs = _load_json_list("lst_imgs")
            if user_points_mode2 < 0:
                user_points_mode2 = 0
            session["user_points_mode2"] = user_points_mode2

    if request.method == "GET":
        user_input = request.args.get("animal")

        if user_input is not None:
            flag_animal = task.check_answer_animal(user_input)
            if flag_animal:
                return redirect(url_for("select_level"))
            else:
                user_points_mode2 -= 5
                if user_points_mode2 < 0:
                    user_points_mode2 = 0
                session["user_points_mode2"] = user_points_mode2
        else:
            user_points_mode2 -= 5
            if user_points_mode2 < 0:
                user_points_mode2 = 0
            session["user_points_mode2"] = user_points_mode2

    name_animal = session.get("name_animal", "")
    user_points_mode2 = int(session.get("user_points_mode2", 0) or 0)
    current_hint = int(session.get("current_hint", 0) or 0)
    btn_hint_text = session.get("btn_hint_text", "Подсказка")
    hint_text = session.get("hint_text", "")
    list_button_img_mode2 = _load_json_list("list_button_img_mode2")
    lst_imgs = _load_json_list("lst_imgs")
    current_question = int(session.get("current_question", 0) or 0)
    lst_tasks = _load_json_list("lst_tasks")
    audio = session.get("audio", "")

    return render_template(
        "mode_two.html",
        question="Послушай диктора и выбери названную им фигуру",
        btn_imges=list_button_img_mode2,
        file_imgs=lst_imgs,
        user_points=user_points_mode2,
        correct_audio=audio,
        correct_question=current_question,
        len_lst_tasks=len(lst_tasks),
        name_animal=name_animal,
        curent_hint=current_hint,
        hint_text=hint_text,
        btn_hint_text=btn_hint_text,
        level_label=session.get("level_label", ""),
    )


# for local develop
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("GAME_PORT", os.environ.get("PORT", "5000"))),
    )
