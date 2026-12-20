import base64
import calendar
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# Zona waktu WIB (server GitHub memakai UTC, jadi "hari ini" harus dihitung manual)
try:
    from zoneinfo import ZoneInfo
    WIB = ZoneInfo("Asia/Jakarta")
except Exception:
    WIB = timezone(timedelta(hours=7))


def sekarang() -> datetime:
    return datetime.now(WIB)


def hari_ini() -> date:
    return sekarang().date()


# ================= KONFIGURASI =================
# Rahasia dibaca dari environment (GitHub Secrets), BUKAN ditulis di file ini.
FONNTE_TOKEN = os.environ.get("FONNTE_TOKEN", "").strip()
TARGET_WA = os.environ.get("TARGET_WA", "").strip()  # 08xxx atau 628xxx
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

KIRIM_WA = os.environ.get("KIRIM_WA", "false").strip().lower() == "true"  # diatur oleh workflow
BASE_URL_YOGYA = "https://www.yogyaonline.co.id/?store_code=325"
STORE_CODE = "325"  # Yogya Junction Sumber Sari
MIN_DISKON_YOGYA = 30  # Yogya: ambil diskon > nilai ini (0 = ambil semua)

MAKS_ARTIKEL_KATALOG = 5       # Berapa artikel yang MASIH BERLAKU yang dibaca
MAKS_KANDIDAT_ARTIKEL = 12     # Berapa artikel diperiksa tanggalnya untuk mencari yang berlaku
MAKS_UMUR_TANPA_PERIODE = 7    # Artikel tanpa periode: dilewati jika terbit lebih dari N hari lalu
UMUR_SALAH_KETIK = 3           # Periode tampak lewat tapi artikel terbit <= N hari lalu -> dianggap salah ketik
TOKO_DIKECUALIKAN = ["hero", "familymart", "Hypermart", "Pasar swalayan", "Mitra Diskon Swalayan", "GUARDIAN", "family mart"]  # Artikel toko ini dilewati (tidak ada di kotamu)
MAKS_GAMBAR_PER_ARTIKEL = 12   # Berapa halaman brosur yang dibaca per artikel
JEDA_ANTAR_GAMBAR = 2          # Detik jeda antar panggilan Gemini
MAKS_COBA_GEMINI = 3           # Berapa putaran semua model dicoba jika server sibuk

# ---- Aturan isi pesan WA (hanya 1 pesan) ----
SKU_PER_TOKO = 20        # Jatah dasar: 20 SKU diskon terbesar per toko
DISKON_BONUS = 40        # Produk berdiskon >= ini boleh melebihi jatah dasar
MAKS_BONUS_PER_TOKO = 10 # Maksimal tambahan di atas jatah dasar per toko
MIN_SKU_PER_TOKO = 8     # Saat dipangkas, tiap toko minimal tetap punya segini
MAKS_KARAKTER_WA = 7000  # Batas panjang pesan WA; kalau lewat, item diskon terkecil dibuang

# Urutan model (model yang berhasil terakhir otomatis dipindah ke depan)
DAFTAR_MODEL = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
]
MODEL_MATI = set()  # model yang 404 dilewati sampai script selesai
# ===============================================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


# ------------------------------------------------------------ UTILITAS
def fmt(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def rp(n: int) -> str:
    return "Rp " + fmt(n)


def tgl(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def toko_dikecualikan(judul: str, link: str):
    """Return kata toko yang dikecualikan jika ada di judul/alamat artikel, kalau tidak None."""
    teks = (judul + " " + link).lower().replace("-", " ").replace("_", " ")
    for kata in TOKO_DIKECUALIKAN:
        if re.search(r"\b" + re.escape(kata.lower()) + r"\b", teks):
            return kata
    return None


def urut_key(it: dict):
    """Diskon terbesar dulu; yang tidak ketahuan diskonnya di bawah."""
    return (it["diskon"] is None, -(it["diskon"] or 0))


def kirim_wa(pesan: str) -> bool:
    if not FONNTE_TOKEN or not TARGET_WA:
        print("   ⚠️ FONNTE_TOKEN atau TARGET_WA belum diisi (cek GitHub Secrets)!")
        return False

    url = "https://api.fonnte.com/send"
    headers = {"Authorization": FONNTE_TOKEN}
    payload = {"target": TARGET_WA, "message": pesan}
    try:
        res = requests.post(url, headers=headers, data=payload, timeout=30)
        print("Status Fonnte:", res.status_code, res.text[:200])
        return res.status_code == 200
    except Exception as e:
        print("Gagal kirim WA via Fonnte:", e)
        return False


# ------------------------------------------------------ FILTER TANGGAL
BULAN_ID = {
    "januari": 1, "februari": 2, "maret": 3, "april": 4, "mei": 5, "juni": 6,
    "juli": 7, "agustus": 8, "september": 9, "oktober": 10, "november": 11, "desember": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "agu": 8, "agt": 8,
    "agust": 8, "sep": 9, "sept": 9, "okt": 10, "nov": 11, "des": 12,
}
BULAN_EN = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}

_B = "(" + "|".join(sorted(BULAN_ID, key=len, reverse=True)) + r")\b"
_SEP = r"(?:[-–—]|s/d|s\.d\.?|sd|sampai|hingga)"

# "30 November - 2 Desember 2026"
RE_RENTANG_BEDA = re.compile(
    r"\b(\d{1,2})\s+" + _B + r"\.?\s*" + _SEP + r"\s*(\d{1,2})\s+" + _B + r"(?:\.?\s+(\d{4}))?",
    re.I,
)
# "18-20 Desember 2026"
RE_RENTANG = re.compile(
    r"\b(\d{1,2})\s*" + _SEP + r"\s*(\d{1,2})\s+" + _B + r"(?:\.?\s+(\d{4}))?",
    re.I,
)
# "20 Desember 2026"
RE_TUNGGAL = re.compile(r"\b(\d{1,2})\s+" + _B + r"(?:\.?\s+(\d{4}))?", re.I)
# "Desember 2026" (tanpa tanggal -> berlaku sampai akhir bulan)
RE_BULAN = re.compile(r"\b" + _B + r"\s+(\d{4})\b", re.I)


def _buat(thn: int, bln: int, hari: int):
    try:
        return date(thn, bln, hari)
    except ValueError:
        return None


def _tahun(y, bln: int, hari: int, today: date) -> int:
    """Tahun dari teks; jika tidak ada, tebak dari tahun ini."""
    if y:
        return int(y)
    thn = today.year
    d = _buat(thn, bln, hari)
    if d and (d - today).days > 180:
        return thn - 1
    return thn


def parse_periode(teks: str, today: date):
    """Cari periode promo di teks. Return (tanggal_mulai, tanggal_akhir) atau None."""
    m = RE_RENTANG_BEDA.search(teks)
    if m:
        d1, m1, d2, m2, y = m.groups()
        b1, b2 = BULAN_ID[m1.lower()], BULAN_ID[m2.lower()]
        t2 = _tahun(y, b2, int(d2), today)
        t1 = t2 if b1 <= b2 else t2 - 1
        a, b = _buat(t1, b1, int(d1)), _buat(t2, b2, int(d2))
        if a and b:
            return a, b

    m = RE_RENTANG.search(teks)
    if m:
        d1, d2, bln, y = m.groups()
        b = BULAN_ID[bln.lower()]
        t = _tahun(y, b, int(d2), today)
        a, z = _buat(t, b, int(d1)), _buat(t, b, int(d2))
        if a and z:
            return a, z

    m = RE_TUNGGAL.search(teks)
    if m:
        d, bln, y = m.groups()
        b = BULAN_ID[bln.lower()]
        t = _tahun(y, b, int(d), today)
        x = _buat(t, b, int(d))
        if x:
            return x, x

    m = RE_BULAN.search(teks)
    if m:
        bln, y = m.groups()
        b, t = BULAN_ID[bln.lower()], int(y)
        akhir = _buat(t, b, calendar.monthrange(t, b)[1])
        if akhir:
            return date(t, b, 1), akhir

    return None


def cari_periode_isi(soup, today: date):
    """Cari periode di isi artikel (kalimat 'periode ...' / 'berlaku ...')."""
    area = soup.select_one(".entry-content") or soup.find("article")
    if not area:
        return None
    teks = " ".join(area.get_text(" ").split())[:6000]
    for m in re.finditer(r"(?:periode|berlaku|masa promo|tanggal)\b[^.]{0,80}", teks, re.I):
        p = parse_periode(m.group(0), today)
        if p:
            return p
    return None


def cari_tanggal_terbit(soup):
    """Tanggal terbit artikel dari meta/time/tulisan 'December 18, 2026'. None jika tidak ada."""
    try:
        for attrs in ({"property": "article:published_time"}, {"itemprop": "datePublished"}):
            tag = soup.find("meta", attrs=attrs)
            if tag and tag.get("content"):
                return date.fromisoformat(tag["content"][:10])

        area = soup.find("article") or soup
        t = area.find("time", attrs={"datetime": True})
        if t:
            return date.fromisoformat(t["datetime"][:10])

        meta = area.select_one(".entry-meta-date, .entry-meta, .mh-meta")
        if meta:
            m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", meta.get_text(" "))
            if m and m.group(1).lower() in BULAN_EN:
                return date(int(m.group(3)), BULAN_EN[m.group(1).lower()], int(m.group(2)))
    except (ValueError, TypeError):
        pass
    return None


def tentukan_pakai(judul: str, soup, today: date):
    """Return (dipakai: bool, alasan: str)."""
    terbit = cari_tanggal_terbit(soup)

    periode, sumber = parse_periode(judul, today), "judul"
    if not periode:
        periode, sumber = cari_periode_isi(soup, today), "isi artikel"

    if periode:
        akhir = periode[1]
        if akhir >= today:
            return True, f"periode sampai {tgl(akhir)} ({sumber})"
        # Periode lewat, tapi artikel baru terbit dan terbit SETELAH periodenya -> kemungkinan salah ketik
        if terbit and akhir < terbit and (today - terbit).days <= UMUR_SALAH_KETIK:
            return True, (
                f"periode di {sumber} tampak lewat ({tgl(akhir)}), tapi artikel terbit "
                f"{tgl(terbit)} -> dianggap salah ketik"
            )
        return False, f"periode berakhir {tgl(akhir)} ({sumber})"

    if terbit:
        umur = (today - terbit).days
        if umur > MAKS_UMUR_TANPA_PERIODE:
            return False, f"tanpa periode, terbit {umur} hari lalu ({tgl(terbit)})"
        return True, f"tanpa periode, terbit {tgl(terbit)}"

    return True, "tanggal tidak ditemukan, tetap dibaca"


# ---------------------------------------------------------------- YOGYA
def cek_yogya() -> dict:
    print("\n--- [1/2] CEK YOGYA ONLINE ---")
    items = []
    url_promo = BASE_URL_YOGYA
    judul = "YOGYA ONLINE (Flash Sale)"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                locale="id-ID",
                timezone_id="Asia/Jakarta",
            )
            page = context.new_page()

            print("1. Membuka halaman utama Yogya Online...")
            page.goto(BASE_URL_YOGYA, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)

            judul_hal = page.title()
            cuplikan = page.locator("body").inner_text()[:200].replace("\n", " ")
            print("   Judul halaman:", judul_hal)
            print("   Cuplikan teks:", cuplikan)

            if "403" in judul_hal or "Forbidden" in judul_hal or "Akses Ditolak" in judul_hal:
                browser.close()
                return {
                    "judul": "YOGYA ONLINE",
                    "link": BASE_URL_YOGYA,
                    "items": [],
                    "catatan": "Akses diblokir oleh Yogya Online (403 Forbidden dari server GitHub/IP luar negeri).",
                }

            lihat_semua_el = page.locator("a[href*='flash-sale']").first
            if lihat_semua_el.count() == 0:
                browser.close()
                return {
                    "judul": "YOGYA ONLINE",
                    "link": BASE_URL_YOGYA,
                    "items": [],
                    "catatan": "Tidak ada sesi Flash Sale aktif saat ini.",
                }

            url_promo = lihat_semua_el.get_attribute("href")
            if url_promo.startswith("/"):
                url_promo = "https://www.yogyaonline.co.id" + url_promo
            if "store_code=" not in url_promo:
                url_promo += ("&" if "?" in url_promo else "?") + f"store_code={STORE_CODE}"

            print("2. Membuka link Flash Sale:", url_promo)
            page.goto(url_promo, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)

            for _ in range(4):
                page.mouse.wheel(0, 2000)
                page.wait_for_timeout(1000)

            badges = page.locator("span.badge.bg-danger")
            total = badges.count()
            print(f"3. Total badge promo ditemukan: {total}")

            for i in range(total):
                badge_el = badges.nth(i)
                badge_text = badge_el.inner_text().strip()
                match = re.search(r"(\d+)\s*%", badge_text)
                if not match:
                    continue

                persen = int(match.group(1))
                if persen <= MIN_DISKON_YOGYA:
                    continue

                card = badge_el.locator("xpath=ancestor::div[contains(@class,'product-promo')]/..")
                nama_el = card.locator("a.product-name").first
                harga_list = card.locator("div.product-price").all_inner_texts()
                harga = " ".join(harga_list[-1].split()) if harga_list else "-"

                nama = " ".join(nama_el.inner_text().split()) if nama_el.count() > 0 else "Tanpa Nama"
                items.append({
                    "diskon": persen,
                    "wa": f"*-{persen}%* {nama} ({harga})",
                    "penuh": f"• *-{persen}%* | {nama} ({harga})",
                })

            browser.close()
    except Exception as e:
        return {"judul": "YOGYA ONLINE", "link": url_promo, "items": [],
                "catatan": f"Gagal dicek: {e}"}

    unik, lihat = [], set()
    for it in items:
        if it["wa"] not in lihat:
            lihat.add(it["wa"])
            unik.append(it)
    unik.sort(key=urut_key)

    catatan = "" if unik else f"Tidak ada produk dengan diskon > {MIN_DISKON_YOGYA}% saat ini."
    return {"judul": judul, "link": url_promo, "items": unik, "catatan": catatan}


# ------------------------------------------------------- KATALOGPROMOSI
def ambil_halaman(url: str):
    try:
        res = requests.get(url, headers=HEADERS, timeout=20)
        res.raise_for_status()
        return BeautifulSoup(res.text, "html.parser")
    except Exception as e:
        print(f"      Gagal membuka {url}: {e}")
        return None


def ambil_promo_terbaru_katalogpromosi(maks_artikel: int) -> list[tuple[str, str]]:
    """Ambil artikel di blok 'PROMO TERBARU HARI INI' halaman depan katalogpromosi.com."""
    daftar = []
    seen = set()
    soup = ambil_halaman("https://katalogpromosi.com/")
    if soup is None:
        return daftar

    container = soup.find(id="mh_posts_list-20") or soup
    for a in container.find_all("a", href=True):
        judul = " ".join(a.get_text().split())
        href = a["href"]
        if (
            len(judul) > 15
            and href.startswith("https://katalogpromosi.com/")
            and href not in seen
            and "/category/" not in href
            and "/tag/" not in href
            and "promo-terbaru" not in href.lower()
            and not re.search(r"/\d{4}/\d{2}/?$", href)
        ):
            seen.add(href)
            daftar.append((judul, href))
        if len(daftar) >= maks_artikel:
            break
    return daftar


def ambil_poin_promo(soup, maks_item: int = 12) -> list[str]:
    """Cadangan: ambil daftar harga dari teks HTML kalau gambar tidak bisa dibaca."""
    area = soup.select_one(".entry-content") or soup
    hasil = []
    for li in area.find_all("li"):
        teks = " ".join(li.get_text().split())
        if "rp" in teks.lower() and 10 < len(teks) < 160 and teks not in hasil:
            hasil.append(teks)
        if len(hasil) >= maks_item:
            break

    if not hasil:
        for p in area.find_all("p"):
            teks = " ".join(p.get_text().split())
            if re.search(r"rp\s*\d", teks, re.IGNORECASE) and 10 < len(teks) < 160 and teks not in hasil:
                hasil.append(teks)
            if len(hasil) >= maks_item:
                break
    return hasil


def _gambar_valid(url: str) -> bool:
    u = url.lower()
    if not u.startswith("http"):
        return False
    if "/wp-content/uploads/" not in u:
        return False
    if not any(ext in u for ext in (".jpg", ".jpeg", ".png", ".webp")):
        return False
    if any(k in u for k in ("logo", "icon", "avatar")):
        return False
    if re.search(r"-\d{2,4}x\d{2,4}\.(jpg|jpeg|png|webp)", u):  # thumbnail kecil
        return False
    return True


def ambil_semua_gambar_katalog(soup, maks_gambar: int) -> list[str]:
    """Ambil semua gambar brosur (halaman-01, 02, dst) di isi artikel, urut dari atas."""
    hasil = []
    seen = set()
    area = soup.select_one(".entry-content") or soup.find("article") or soup

    for img in area.find_all("img"):
        kandidat = []
        parent_a = img.find_parent("a", href=True)
        if parent_a:
            kandidat.append(parent_a["href"])
        for attr in ("data-src", "data-lazy-src", "data-orig-file", "src"):
            if img.get(attr):
                kandidat.append(img[attr])

        for url in kandidat:
            if _gambar_valid(url):
                if url not in seen:
                    seen.add(url)
                    hasil.append(url)
                break

        if len(hasil) >= maks_gambar:
            break
    return hasil


# --------------------------------------------------- PARSE HASIL GEMINI
def ke_angka(v):
    """Ubah 12900 / '12.900' / 'Rp 12.900' jadi int. None jika tidak bisa."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    digit = re.sub(r"[^\d]", "", str(v))
    return int(digit) if digit else None


def parse_json_produk(teks: str) -> list[dict]:
    """Baca JSON dari Gemini. Kalau terpotong/rusak, selamatkan objek yang utuh."""
    teks = teks.strip()
    teks = re.sub(r"^```(?:json)?\s*", "", teks)
    teks = re.sub(r"\s*```$", "", teks)
    try:
        data = json.loads(teks)
        if isinstance(data, dict):
            data = data.get("produk") or data.get("items") or [data]
        return [x for x in data if isinstance(x, dict)]
    except ValueError:
        hasil = []
        for m in re.findall(r"\{[^{}]*\}", teks):
            try:
                obj = json.loads(m)
                if isinstance(obj, dict):
                    hasil.append(obj)
            except ValueError:
                continue
        return hasil


def hitung_diskon(hn, hp, label):
    if hn and hp and hn > hp:
        d = round((hn - hp) * 100 / hn)
        if 0 < d <= 90:
            return d
    if label and 0 < label <= 90:
        return label
    return None


def buat_item(mentah: dict):
    """Ubah 1 produk mentah dari Gemini jadi item siap tampil (wa = ringkas, penuh = lengkap)."""
    nama = " ".join(str(mentah.get("nama") or "").split())
    if not nama:
        return None
    hn = ke_angka(mentah.get("harga_normal"))
    hp = ke_angka(mentah.get("harga_promo"))
    label = ke_angka(mentah.get("diskon_persen"))
    ket = " ".join(str(mentah.get("ket") or "").split())
    if not hp and not ket:
        return None

    d = hitung_diskon(hn, hp, label)
    ada_coret = bool(hn and hp and hn > hp)

    wa = (f"*-{d}%* " if d else "") + nama
    if hp:
        wa += f" Rp{fmt(hp)}"
    if ada_coret:
        wa += f" ({fmt(hn)})"
    if ket:
        wa += f" [{ket}]"

    penuh = "• " + (f"*-{d}%* | " if d else "") + nama
    if hp:
        penuh += f" - {rp(hp)}"
    if ada_coret:
        penuh += f" (normal {rp(hn)})"
    if ket:
        penuh += f" [{ket}]"

    return {"diskon": d, "wa": wa, "penuh": penuh, "kunci": (nama.lower(), hp)}


# --------------------------------------------------------------- GEMINI
def baca_gambar_gemini(url_gambar: str, judul: str, no: int, total: int):
    """Return list produk (bisa kosong), atau None kalau semua model gagal."""
    if not GEMINI_API_KEY:
        return None

    try:
        img_res = requests.get(url_gambar, headers=HEADERS, timeout=30)
        img_res.raise_for_status()
        img_b64 = base64.b64encode(img_res.content).decode("utf-8")
        mime = img_res.headers.get("Content-Type", "image/jpeg").split(";")[0]
    except Exception as e:
        print(f"      Gagal unduh gambar {no}/{total}: {e}")
        return None

    prompt = (
        f"Ini halaman {no} dari {total} brosur promo: {judul}. "
        "Ekstrak SEMUA produk yang tampil di halaman ini beserta harganya, jangan ada yang dilewati "
        "dan jangan memilih-milih. Balas HANYA dengan JSON array. Tiap elemen berbentuk: "
        '{"nama": "merk + nama produk + ukuran", '
        '"harga_normal": angka rupiah tanpa titik/koma (harga coret) atau null, '
        '"harga_promo": angka rupiah tanpa titik/koma atau null, '
        '"diskon_persen": angka bulat dari label diskon di brosur atau null, '
        '"ket": syarat promo singkat misalnya "Beli 2 Gratis 1" atau string kosong}. '
        "Jika halaman tidak berisi produk dan harga (misalnya sampul atau iklan), balas []."
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime, "data": img_b64}},
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0,
        },
    }

    headers_gemini = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY.strip(),
    }

    for putaran in range(1, MAKS_COBA_GEMINI + 1):
        urutan = [m for m in DAFTAR_MODEL if m not in MODEL_MATI]
        if not urutan:
            break

        for model in urutan:
            endpoint = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent"
            )
            try:
                res = requests.post(endpoint, headers=headers_gemini, json=payload, timeout=90)
            except Exception as e:
                print(f"      Model {model} error: {e}")
                continue

            if res.status_code == 200:
                try:
                    data = res.json()
                except ValueError:
                    print(f"      Model {model}: respons tidak valid, coba model lain.")
                    continue

                kandidat = (data.get("candidates") or [{}])[0]
                bagian = (kandidat.get("content") or {}).get("parts") or []
                teks = "".join(b.get("text", "") for b in bagian).strip()
                alasan = kandidat.get("finishReason", "")

                if not teks:
                    if alasan == "STOP" and not data.get("promptFeedback", {}).get("blockReason"):
                        print("      (Halaman ini tidak berisi daftar produk, dilewati)")
                        return []
                    print(f"      Model {model}: respons diblokir/terpotong ({alasan}), coba model lain.")
                    continue

                produk = parse_json_produk(teks)
                if not produk and teks.strip() not in ("[]", ""):
                    print(f"      Model {model}: JSON tidak terbaca, coba model lain.")
                    continue

                if DAFTAR_MODEL[0] != model:
                    DAFTAR_MODEL.remove(model)
                    DAFTAR_MODEL.insert(0, model)
                    print(f"      (Memakai {model} untuk gambar berikutnya)")

                if not produk:
                    print("      (Halaman ini tidak berisi daftar produk, dilewati)")
                else:
                    print(f"      -> {len(produk)} produk terbaca")
                return produk

            if res.status_code in (429, 500, 503):
                print(f"      Model {model} sibuk ({res.status_code}), coba model lain...")
                continue

            if res.status_code == 404:
                print(f"      Model {model} tidak tersedia (404), dilewati.")
                MODEL_MATI.add(model)
                continue

            print(f"      Model {model} gagal ({res.status_code}): {res.text[:150]}")

        if putaran < MAKS_COBA_GEMINI:
            tunggu = 5 * putaran
            print(f"      Semua model sibuk, tunggu {tunggu} detik lalu coba lagi...")
            time.sleep(tunggu)

    print(f"      Semua model gagal membaca gambar {no}/{total}.")
    return None


# -------------------------------------------------------- KATALOG (LOOP)
def proses_artikel(judul: str, link: str, soup, punya_gemini: bool) -> dict:
    items = []
    sudah = set()

    if punya_gemini:
        gambar = ambil_semua_gambar_katalog(soup, MAKS_GAMBAR_PER_ARTIKEL)
        print(f"      Ditemukan {len(gambar)} gambar brosur")
        for n, url_img in enumerate(gambar, 1):
            print(f"      Membaca gambar {n}/{len(gambar)}...")
            produk = baca_gambar_gemini(url_img, judul, n, len(gambar))
            for mentah in produk or []:
                it = buat_item(mentah)
                if not it or it["kunci"] in sudah:
                    continue
                sudah.add(it["kunci"])
                items.append(it)
            if n < len(gambar):
                time.sleep(JEDA_ANTAR_GAMBAR)

    catatan = ""
    if items:
        items.sort(key=urut_key)
    else:
        print("      Memakai teks HTML sebagai cadangan...")
        for teks in ambil_poin_promo(soup, maks_item=12):
            items.append({"diskon": None, "wa": teks, "penuh": f"• {teks}", "kunci": (teks, None)})
        if not items:
            catatan = "(Detail daftar berupa gambar, lihat link)"

    return {"judul": judul, "link": link, "items": items, "catatan": catatan}


def cek_semua_katalogpromosi() -> list[dict]:
    print("\n--- [2/2] CEK PROMO TERBARU KATALOGPROMOSI.COM ---")
    kandidat = ambil_promo_terbaru_katalogpromosi(MAKS_KANDIDAT_ARTIKEL)
    if not kandidat:
        return [{"judul": "KATALOG PROMOSI", "link": "https://katalogpromosi.com/", "items": [],
                 "catatan": "Tidak ada artikel terbaru yang bisa diambil."}]

    punya_gemini = bool(GEMINI_API_KEY)
    today = hari_ini()
    print(f"   Tanggal hari ini: {tgl(today)}")
    print(f"   {len(kandidat)} artikel kandidat, mencari {MAKS_ARTIKEL_KATALOG} yang masih berlaku...")

    hasil = []
    for judul, link in kandidat:
        if len(hasil) >= MAKS_ARTIKEL_KATALOG:
            break

        print(f"\n   Memeriksa: {judul}")
        kata = toko_dikecualikan(judul, link)
        if kata:
            print(f"      ✖ Dilewati: toko dikecualikan ({kata})")
            continue

        soup = ambil_halaman(link)
        if soup is None:
            print("      ✖ Dilewati: halaman gagal dibuka")
            continue

        pakai, alasan = tentukan_pakai(judul, soup, today)
        if not pakai:
            print(f"      ✖ Dilewati: {alasan}")
            continue

        print(f"      ✔ Dipakai ({len(hasil) + 1}/{MAKS_ARTIKEL_KATALOG}): {alasan}")
        hasil.append(proses_artikel(judul, link, soup, punya_gemini))

    if not hasil:
        return [{"judul": "KATALOG PROMOSI", "link": "https://katalogpromosi.com/", "items": [],
                 "catatan": "Semua artikel terbaru sudah lewat periodenya."}]
    return hasil


# ------------------------------------------------- SUSUN PESAN WA (1 PESAN)
def susun_pesan(tokos: list[dict], pilihan: list[list[dict]]) -> str:
    tanggal = sekarang().strftime("%d/%m/%Y %H:%M")
    bagian = [f"🛒 *REKAP PROMO {tanggal}*\n_Urut diskon terbesar per toko_"]
    for t, items in zip(tokos, pilihan):
        blok = [f"*{t['judul']}*"]
        if items:
            blok += [it["wa"] for it in items]
        else:
            blok.append(t.get("catatan") or "(Tidak ada data)")
        if t.get("link"):
            blok.append(f"🔗 {t['link']}")
        bagian.append("\n".join(blok))
    return "\n\n".join(bagian)


def pilih_item(tokos: list[dict]) -> list[list[dict]]:
    """Jatah dasar SKU_PER_TOKO + bonus untuk diskon besar, lalu dipangkas agar muat 1 pesan WA."""
    pilihan = []
    for t in tokos:
        urut = t["items"]  # sudah terurut diskon terbesar
        dasar = urut[:SKU_PER_TOKO]
        bonus = [it for it in urut[SKU_PER_TOKO:] if (it["diskon"] or 0) >= DISKON_BONUS]
        pilihan.append(dasar + bonus[:MAKS_BONUS_PER_TOKO])

    while len(susun_pesan(tokos, pilihan)) > MAKS_KARAKTER_WA:
        calon = None
        for i, p in enumerate(pilihan):
            if len(p) > MIN_SKU_PER_TOKO:
                skor = (p[-1]["diskon"] or 0, -len(p))
                if calon is None or skor < calon[0]:
                    calon = (skor, i)
        if calon is None:
            break
        pilihan[calon[1]].pop()
    return pilihan


def susun_lengkap(tokos: list[dict]) -> str:
    waktu = sekarang().strftime("%d/%m/%Y %H:%M")
    bagian = [f"DAFTAR LENGKAP PROMO ({waktu})"]
    for t in tokos:
        blok = [f"*{t['judul']}*"]
        if t["items"]:
            blok.append(f"_{len(t['items'])} produk, urut diskon terbesar_")
            blok += [it["penuh"] for it in t["items"]]
        else:
            blok.append(t.get("catatan") or "(Tidak ada data)")
        if t.get("link"):
            blok.append(f"🔗 {t['link']}")
        bagian.append("\n".join(blok))
    return "\n\n━━━━━━━━━━━━━━\n\n".join(bagian)


def main():
    print(f"Waktu sekarang (WIB): {sekarang().strftime('%d/%m/%Y %H:%M')}")
    if not GEMINI_API_KEY:
        print("⚠️ GEMINI_API_KEY kosong: brosur gambar tidak akan dibaca.")
    tokos = [cek_yogya()] + cek_semua_katalogpromosi()

    pilihan = pilih_item(tokos)
    pesan_wa = susun_pesan(tokos, pilihan)
    lengkap = susun_lengkap(tokos)

    print("\n================ HASIL PREVIEW WA ================\n")
    print(pesan_wa)
    print("\n==================================================")
    jumlah = ", ".join(f"{t['judul'][:25]}: {len(p)}" for t, p in zip(tokos, pilihan))
    print(f"\nPanjang pesan WA: {len(pesan_wa)} karakter (batas {MAKS_KARAKTER_WA})")
    print(f"SKU tampil per toko -> {jumlah}")

    try:
        with open("hasil_wa.txt", "w", encoding="utf-8") as f:
            f.write(pesan_wa)
        with open("hasil_lengkap.txt", "w", encoding="utf-8") as f:
            f.write(lengkap)
        print("\n✅ Disimpan: hasil_wa.txt (untuk WA) dan hasil_lengkap.txt (semua SKU)")
    except Exception as e:
        print("Gagal menyimpan file hasil:", e)

    if KIRIM_WA:
        print("\nMengirim 1 pesan ke WhatsApp via Fonnte...")
        kirim_wa(pesan_wa)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("\nTERJADI ERROR:", e)
        raise SystemExit(1)  # supaya GitHub menandai run ini gagal
    finally:
        if not os.environ.get("GITHUB_ACTIONS"):
            input("\nTekan ENTER untuk menutup...")
