#!/usr/bin/env python3
"""Собирает книгу рецептов из папки с файлами .md (и фото) в готовый набор файлов артефакта.

Запуск (так делает GitHub Action «Собрать книгу»):
    python3 -I tools/build_book.py recipes OUT_DIR

SRC_DIR   папка с рецептами (в репозитории это recipes/). README.md рецептом не считается.
OUT_DIR   сюда пишутся index.html, recipes.json и photos/<id>.<ext>.
          Папка очищается перед сборкой.
--cache DIR  папка с прошлой сборкой фото (photos/ в корне репозитория): фото по ссылкам
          берутся оттуда, если ссылка не менялась, и не скачиваются заново.
--live    JSON-ответ list_files по артефакту (с полями files[].path и files[].sha256).
          Тогда скрипт сравнит сборку с опубликованной версией и напишет
          RESULT: CHANGED или RESULT: UNCHANGED.

Файлы не по шаблону пропускаются (книга не ломается), а их список печатается в отчёте.
Только стандартная библиотека; Pillow, если есть, используется, чтобы уменьшить большие фото.
"""
import hashlib
import json
import os
import re
import shutil
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "site", "index.html")
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
CAT_ORDER = ["Завтраки", "Супы", "Основные блюда", "Салаты", "Выпечка", "Десерты", "Напитки"]
FIELDS = ("title", "category", "time", "servings", "level", "photo", "photo_credit", "photo_focus", "photo_crop", "description")
FRACS = {"½": 0.5, "¼": 0.25, "¾": 0.75, "⅓": 1 / 3, "⅔": 2 / 3, "⅛": 0.125}
TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "j", "k", "l", "m", "n", "o", "p",
                     "r", "s", "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))
MAX_PHOTO_SIDE = 1600


def slug(stem):
    out = []
    for ch in stem.lower():
        if ch in TRANSLIT:
            out.append(TRANSLIT[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    s = re.sub(r"-+", "-", "".join(out)).strip("-")
    if not s:
        s = "r" + hashlib.sha1(stem.encode()).hexdigest()[:8]
    if s[0].isdigit():
        s = "r-" + s
    return s[:60]


def unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v.strip()


NUM_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)?\s*([½¼¾⅓⅔⅛]|\d+/\d+)?(?=\s|$|[^\d\s/–—-])\s*(.*)$")


def parse_amount(text):
    """'500 г' -> {'q':500,'u':'г'}; '1½ ч. л.' -> q 1.5; 'по вкусу' -> {'note':...}.
    Диапазоны вроде '2–3 шт' не пересчитываются и идут как текст."""
    t = text.strip()
    if re.match(r"^\s*\d+(?:[.,]\d+)?\s*[–—-]\s*\d", t):
        return {"note": t}
    m = NUM_RE.match(t)
    if not m or (m.group(1) is None and m.group(2) is None):
        return {"note": t}
    q = float(m.group(1).replace(",", ".")) if m.group(1) else 0.0
    fr = m.group(2)
    if fr:
        if "/" in fr:
            a, b = fr.split("/")
            if int(b) == 0:
                return {"note": t}
            q += int(a) / int(b)
        else:
            q += FRACS[fr]
    if q <= 0:
        return {"note": t}
    q = int(q) if q == int(q) else round(q, 4)
    return {"q": q, "u": m.group(3).strip()}


def parse_recipe(text, fname):
    """Возвращает (recipe_dict, problems, warnings). Если problems не пуст, рецепт пропускается."""
    problems, warnings = [], []
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    lines = text.split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines) or lines[i].strip() != "---":
        return None, ["нет шапки между строками ---"], warnings
    meta = {}
    j = i + 1
    while j < len(lines) and lines[j].strip() != "---":
        ln = lines[j]
        if ln.strip() and not ln.lstrip().startswith("#"):
            if ":" not in ln:
                warnings.append(f"строка шапки без двоеточия пропущена: «{ln.strip()[:40]}»")
            else:
                k, v = ln.split(":", 1)
                k = k.strip().lower()
                if k in FIELDS:
                    meta[k] = unquote(v)
                else:
                    warnings.append(f"неизвестное поле шапки «{k}» пропущено")
        j += 1
    if j >= len(lines):
        return None, ["шапка не закрыта строкой ---"], warnings
    body = lines[j + 1:]

    sections, cur = {}, None
    for ln in body:
        m = re.match(r"^##\s+(.+?)\s*#*\s*$", ln)
        if m:
            cur = m.group(1).strip().lower()
            sections.setdefault(cur, [])
            continue
        if cur is not None:
            sections[cur].append(ln)

    def find(*names):
        for k, v in sections.items():
            if any(k.startswith(n) for n in names):
                return v
        return None

    title = meta.get("title", "")
    if not title:
        problems.append("нет поля title")
    category = meta.get("category", "")
    if not category:
        problems.append("нет поля category")
    try:
        servings = int(re.match(r"^\s*(\d+)", meta.get("servings", "")).group(1))
        if servings < 1 or servings > 100:
            raise ValueError
    except Exception:
        servings = None
        problems.append("servings должно быть числом, например 4")
    for k in ("time", "level", "description"):
        if not meta.get(k):
            warnings.append(f"нет поля {k}")

    ing_lines = find("ингредиент")
    ing = []
    if ing_lines is None:
        problems.append("нет раздела «## Ингредиенты»")
    else:
        for ln in ing_lines:
            s = ln.strip()
            if not s:
                continue
            m = re.match(r"^[-*+]\s+(.+)$", s)
            if not m:
                if s.startswith("#"):
                    continue
                warnings.append(f"строка в ингредиентах не по шаблону пропущена: «{s[:40]}»")
                continue
            item = m.group(1).strip()
            if ": " in item:
                name, amt = item.rsplit(": ", 1)
                entry = {"n": name.strip()}
                entry.update(parse_amount(amt))
            elif item.endswith(":"):
                entry = {"n": item[:-1].strip(), "note": ""}
            else:
                entry = {"n": item, "note": ""}
                warnings.append(f"у ингредиента «{item[:30]}» нет количества после двоеточия")
            ing.append(entry)
        if not ing:
            problems.append("в разделе «Ингредиенты» нет ни одной строки «- Продукт: количество»")

    step_lines = find("приготовлен", "шаги", "способ")
    steps, hot = [], []
    if step_lines is None:
        problems.append("нет раздела «## Приготовление»")
    else:
        for ln in step_lines:
            s = ln.strip()
            m = re.match(r"^\d+[.)]\s+(.+)$", s)
            if m:
                text_ = m.group(1).strip()
                if text_.startswith("!"):  # «1. ! …» — важный шаг, книга его выделяет
                    text_ = text_.lstrip("!").strip()
                    hot.append(len(steps))
                steps.append(text_)
            elif s and steps and ln[:1] in (" ", "\t"):
                steps[-1] += " " + s  # продолжение шага с отступом
            elif s:
                warnings.append(f"строка в приготовлении без номера пропущена: «{s[:40]}»")
        if not steps:
            problems.append("в разделе «Приготовление» нет нумерованных шагов «1. …»")

    tip_lines = find("совет")
    tip = " ".join(l.strip() for l in (tip_lines or []) if l.strip()) if tip_lines else ""

    keep = []
    for ln in find("не забыть", "не забудьте", "важно") or []:
        st = ln.strip()
        m = re.match(r"^[-*+]\s+(.+)$", st)
        if m:
            keep.append(m.group(1).strip())
        elif st and keep and ln[:1] in (" ", "\t"):
            keep[-1] += " " + st
        elif st:
            keep.append(st)

    known = {"ингредиент", "приготовлен", "шаги", "способ", "совет", "не забыть", "не забудьте", "важно"}
    for k in sections:
        if not any(k.startswith(n) for n in known):
            warnings.append(f"раздел «## {k}» книга не показывает")

    if problems:
        return None, problems, warnings
    return {
        "title": title,
        "cat": category,
        "time": meta.get("time", ""),
        "serves": servings,
        "level": meta.get("level", ""),
        "intro": meta.get("description", ""),
        "ing": ing,
        "steps": steps,
        "hot": hot,
        "keep": keep,
        "tip": tip,
        "_photo_field": meta.get("photo", ""),
        "_credit": meta.get("photo_credit", ""),
        "_focus": meta.get("photo_focus", ""),
        "_crop": meta.get("photo_crop", ""),
    }, problems, warnings


def parse_crop(v):
    """«top 35%, left 10%» -> {'top': .35, 'left': .1}; пустая строка -> {}."""
    out = {}
    for part in v.replace(";", ",").split(","):
        m = re.match(r"^\s*(top|bottom|left|right)\s+(\d{1,2})\s*%?\s*$", part.lower())
        if m:
            out[m.group(1)] = int(m.group(2)) / 100
    return out


def save_photo(src, dst_noext, crop=None):
    """Копирует фото, уменьшая большие (если есть Pillow) и обрезая края по crop. Возвращает имя файла."""
    ext = os.path.splitext(src)[1].lower()
    if ext == ".jpeg":
        ext = ".jpg"
    try:
        from PIL import Image, ImageOps  # type: ignore
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            if crop:
                w, h = im.size
                box = (int(w * crop.get("left", 0)), int(h * crop.get("top", 0)),
                       int(w * (1 - crop.get("right", 0))), int(h * (1 - crop.get("bottom", 0))))
                if box[2] - box[0] > w * .2 and box[3] - box[1] > h * .2:
                    im = im.crop(box)
            if crop or max(im.size) > MAX_PHOTO_SIDE or os.path.getsize(src) > 600_000:
                im.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE))
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                out = dst_noext + ".jpg"
                im.save(out, "JPEG", quality=82, optimize=True, progressive=True)
                return os.path.basename(out)
    except ImportError:
        pass
    except Exception as e:  # битый файл: копируем как есть, браузер разберётся
        print(f"  ! фото {os.path.basename(src)}: не удалось обработать ({e}), копирую как есть")
    out = dst_noext + ext
    shutil.copyfile(src, out)
    return os.path.basename(out)


def remote_url(field):
    """Ссылка на фото из шапки -> (адрес, откуда качать, ошибка)."""
    from urllib.parse import urlsplit, parse_qsl, urlencode, urlunsplit
    u = urlsplit(field)
    if u.scheme != "https" or not u.hostname:
        return None, "ссылка на фото должна начинаться с https://"
    if u.hostname in ("unsplash.com", "www.unsplash.com"):
        return None, ("это ссылка на страницу Unsplash, а нужна ссылка на саму картинку: "
                      "на странице фото нажмите на снимок правой кнопкой → «Копировать адрес изображения»")
    if u.hostname == "images.unsplash.com":
        q = dict(parse_qsl(u.query))
        q = {"fm": "jpg", "q": "80", "w": str(MAX_PHOTO_SIDE)} | {k: v for k, v in q.items() if k in ("crop", "fp-x", "fp-y")}
        return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), "")), None
    return field, None


def fetch_photo(url, dst_noext, crop=None):
    """Скачивает фото по ссылке и сохраняет как dst_noext.jpg. Возвращает имя файла или текст ошибки."""
    import tempfile
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "recipe-book-builder/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read(25_000_001)
    except Exception as e:
        return None, f"не удалось скачать ({e})"
    if len(data) > 25_000_000:
        return None, "файл больше 25 МБ"
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
        return None, "по ссылке не картинка JPG, PNG или WEBP"
    fd, tmp = tempfile.mkstemp(suffix=".jpg" if data[:2] == b"\xff\xd8" else ".png" if data[:4] == b"\x89PNG" else ".webp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return save_photo(tmp, dst_noext, crop), None
    finally:
        os.unlink(tmp)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    live = None
    if "--live" in argv:
        live = argv[argv.index("--live") + 1]
        args.remove(live)
    cache = None
    if "--cache" in argv:
        cache = argv[argv.index("--cache") + 1]
        args.remove(cache)
        cache = os.path.abspath(cache)
    try:
        with open(os.path.join(cache, "sources.json"), encoding="utf-8") as f:
            cached = json.load(f) if cache else {}
    except (OSError, ValueError, TypeError):
        cached = {}
    sources = {}
    if len(args) != 2:
        print(__doc__)
        return 2
    src, out = (os.path.abspath(a) for a in args)
    if not os.path.isdir(src):
        print(f"нет папки {src}")
        return 2
    if os.path.commonpath([src, out]) in (src, out):
        print("SRC_DIR и OUT_DIR не должны быть вложены друг в друга")
        return 2
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "photos"))

    names = sorted(os.listdir(src))
    by_lower = {n.lower(): n for n in names}
    images = {n for n in names if n.lower().endswith(PHOTO_EXT)}
    used_images = set()
    recipes, skipped, notes = [], [], []
    ids = set()

    for name in names:
        path = os.path.join(src, name)
        if not os.path.isfile(path) or not name.lower().endswith(".md"):
            continue
        if name.lower() == "readme.md":
            continue
        stem = os.path.splitext(name)[0]
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except UnicodeDecodeError:
            skipped.append((name, ["файл не в кодировке UTF-8"]))
            continue
        rec, problems, warnings = parse_recipe(text, name)
        if rec is None:
            skipped.append((name, problems))
            continue
        rid = slug(stem)
        base, n = rid, 2
        while rid in ids:
            rid = f"{base}-{n}"
            n += 1
        ids.add(rid)
        rec["id"] = rid

        photo_field = rec.pop("_photo_field")
        credit, focus, crop_txt = rec.pop("_credit"), rec.pop("_focus"), rec.pop("_crop")
        crop = parse_crop(crop_txt)
        if crop_txt and not crop:
            warnings.append("photo_crop не понят, пример: top 30%")
        url = None
        if photo_field.lower().startswith(("http://", "https://")):
            url, err = remote_url(photo_field)
            if err:
                warnings.append(err + ", будет рисунок")
        if url or photo_field.lower().startswith("http"):
            photo_field_local = ""
        else:
            photo_field_local = photo_field
        candidates = []
        if photo_field_local:
            candidates.append(photo_field_local)
        candidates += [stem + e for e in PHOTO_EXT]
        photo_src = None
        for c in candidates:
            real = by_lower.get(os.path.basename(c).lower())
            if real and real in images:
                photo_src = real
                break
        if photo_field_local and (photo_src is None or photo_src.lower() != os.path.basename(photo_field_local).lower()):
            if photo_src is None:
                warnings.append(f"фото «{photo_field_local}» не найдено в папке, будет рисунок")
            else:
                warnings.append(f"фото «{photo_field_local}» не найдено, взято {photo_src}")
        rec["photo"], rec["credit"], rec["focus"] = "", "", ""
        if photo_src:  # своё фото в папке всегда главнее ссылки
            used_images.add(photo_src)
            fn = save_photo(os.path.join(src, photo_src), os.path.join(out, "photos", rid))
            rec["photo"] = "photos/" + fn
        elif url:
            fn = None
            old = os.path.join(cache, rid + ".jpg") if cache else None
            key = url + ("#crop=" + ",".join(f"{k}{v}" for k, v in sorted(crop.items())) if crop else "")
            if old and cached.get(rid) == key and os.path.isfile(old):
                fn = rid + ".jpg"
                shutil.copyfile(old, os.path.join(out, "photos", fn))
            else:
                fn, err = fetch_photo(url, os.path.join(out, "photos", rid), crop)
                if err:
                    warnings.append(f"фото по ссылке: {err}, будет рисунок")
            if fn:
                if fn.endswith(".jpg"):
                    sources[rid] = key
                rec["photo"] = "photos/" + fn
                rec["credit"] = credit
                rec["focus"] = focus
        if rec["photo"]:  # метка версии: новое фото с тем же именем не застрянет в кэше браузера
            with open(os.path.join(out, rec["photo"]), "rb") as fh:
                rec["photo"] += "?v=" + hashlib.sha1(fh.read()).hexdigest()[:10]
        recipes.append(rec)
        if warnings:
            notes.append((name, warnings))

    def order(r):
        c = r["cat"]
        return (CAT_ORDER.index(c) if c in CAT_ORDER else len(CAT_ORDER), c.lower(), r["title"].lower(), r["id"])

    recipes.sort(key=order)
    keyed = [{k: r[k] for k in ("id", "title", "cat", "time", "serves", "level", "photo", "credit", "focus", "intro", "ing", "steps", "hot", "keep", "tip")}
             for r in recipes]
    with open(os.path.join(out, "recipes.json"), "w", encoding="utf-8") as f:
        json.dump({"recipes": keyed}, f, ensure_ascii=False, indent=1, sort_keys=False)
        f.write("\n")
    if sources:
        with open(os.path.join(out, "photos", "sources.json"), "w", encoding="utf-8") as f:
            json.dump(sources, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
    # всё из site/ (index.html, а также CNAME, .nojekyll и т. п. для GitHub Pages)
    site_dir = os.path.dirname(PAGE)
    for fn in sorted(os.listdir(site_dir)):
        full = os.path.join(site_dir, fn)
        if os.path.isfile(full):
            shutil.copyfile(full, os.path.join(out, fn))

    other = sorted(n for n in names if n not in used_images and n.lower() != "readme.md"
                   and not n.lower().endswith(".md") and os.path.isfile(os.path.join(src, n)))

    # ---- отчёт ----
    print(f"Рецептов в книге: {len(recipes)}")
    for r in recipes:
        print(f"  - {r['title']} ({r['cat']}){' + фото' if r['photo'] else ''}  #{r['id']}")
    if skipped:
        print(f"Пропущено файлов не по шаблону: {len(skipped)}")
        for n_, ps in skipped:
            print(f"  ✗ {n_}: " + "; ".join(ps))
    if notes:
        print("Замечания (рецепт в книге, но стоит поправить):")
        for n_, ws in notes:
            print(f"  ~ {n_}: " + "; ".join(ws))
    if other:
        print("Файлы без рецепта (не попали в книгу): " + ", ".join(other))

    files = []
    for root, _, fs in os.walk(out):
        for fn in fs:
            full = os.path.join(root, fn)
            files.append({"as": os.path.relpath(full, out).replace(os.sep, "/"), "path": full, "sha256": sha256(full)})
    files.sort(key=lambda x: x["as"])
    with open(os.path.join(os.path.dirname(out), os.path.basename(out) + ".files.json"), "w", encoding="utf-8") as f:
        json.dump(files, f, ensure_ascii=False, indent=1)
    print(f"Файлов для публикации: {len(files)} (список: {out}.files.json)")

    if live:
        with open(live, encoding="utf-8") as f:
            data = json.load(f)
        lf = data.get("files", data) if isinstance(data, dict) else data
        live_map = {x["path"]: x.get("sha256") for x in lf}
        new_map = {x["as"]: x["sha256"] for x in files}
        added = sorted(set(new_map) - set(live_map))
        removed = sorted(set(live_map) - set(new_map))
        changed = sorted(k for k in set(new_map) & set(live_map) if new_map[k] != live_map[k])
        if added or removed or changed:
            print("RESULT: CHANGED")
            for lbl, xs in (("добавлено", added), ("удалено", removed), ("изменено", changed)):
                if xs:
                    print(f"  {lbl}: " + ", ".join(xs))
        else:
            print("RESULT: UNCHANGED")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
