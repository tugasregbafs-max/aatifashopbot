import os
import re
import json
import math
from datetime import datetime, timezone, timedelta
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from google import genai
from google.genai import types
from upstash_redis import Redis
from groq import Groq
from ddgs import DDGS

app = FastAPI()

# --- KONFIGURASI ENVIRONMENT VARIABLES ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip()
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
ADMIN_CHAT_ID = str(os.environ.get("ADMIN_CHAT_ID", "")).strip()

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
redis = Redis(url=UPSTASH_URL, token=UPSTASH_TOKEN) if (UPSTASH_URL and UPSTASH_TOKEN) else None

MAX_HISTORY = 14


def waktu_wib() -> datetime:
    return datetime.now(timezone(timedelta(hours=7)))


# --- DATABASE KATALOG, STOK ATOMIK, ONGKIR, PROMO, PESANAN & SOP (REDIS) ---
def ambil_katalog() -> dict:
    if not redis:
        return {}
    try:
        data = redis.get("toko:katalog")
        katalog = json.loads(data) if data else {}
        for nama in katalog:
            stok_atomik = redis.hget("toko:stok_atomik", nama)
            if stok_atomik is not None:
                katalog[nama]["stok"] = int(stok_atomik)
        return katalog
    except Exception:
        return {}


def simpan_katalog(katalog: dict):
    if redis:
        redis.set("toko:katalog", json.dumps(katalog))
        for nama, info in katalog.items():
            redis.hset("toko:stok_atomik", nama, int(info.get("stok", 0)))


def potong_stok_atomik(nama_produk: str, jumlah: int) -> tuple[bool, int]:
    """Mengurangi stok secara atomik di Redis agar aman dari transaksi bersamaan."""
    if not redis:
        return False, 0
    katalog = ambil_katalog()
    if nama_produk not in katalog:
        return False, 0
    stok_baru = redis.hincrby("toko:stok_atomik", nama_produk, -jumlah)
    if stok_baru < 0:
        redis.hincrby("toko:stok_atomik", nama_produk, jumlah)
        return False, int(redis.hget("toko:stok_atomik", nama_produk) or 0)
    katalog[nama_produk]["stok"] = stok_baru
    redis.set("toko:katalog", json.dumps(katalog))
    return True, stok_baru


def ambil_promo() -> dict:
    if not redis:
        return {}
    try:
        data = redis.get("toko:promo")
        return json.loads(data) if data else {}
    except Exception:
        return {}


def simpan_promo(promo: dict):
    if redis:
        redis.set("toko:promo", json.dumps(promo))


def ambil_aturan_ongkir() -> str:
    if not redis:
        return "Belum ada pengaturan ongkir."
    try:
        return redis.get("toko:ongkir") or (
            "Belum ada tarif khusus dari Admin. Gunakan estimasi JNE Reguler / J&T EZ via pencarian internet jika diperlukan."
        )
    except Exception:
        return ""


def ambil_sop_toko() -> str:
    if not redis:
        return "Belum ada info toko."
    try:
        return redis.get("toko:sop") or "Belum ada SOP/info rekening pembayaran yang diatur pemilik toko."
    except Exception:
        return ""


# --- PENYIMPANAN PESANAN PER-INVOICE (ANTI-BENTROK) ---
def simpan_satu_pesanan(order: dict):
    if not redis:
        return
    inv = order["invoice"]
    redis.set(f"toko:order:{inv}", json.dumps(order))
    idx_raw = redis.get("toko:order_index")
    idx_list = json.loads(idx_raw) if idx_raw else []
    if inv not in idx_list:
        idx_list.append(inv)
        redis.set("toko:order_index", json.dumps(idx_list))


def ambil_satu_pesanan(no_invoice: str) -> dict | None:
    if not redis:
        return None
    try:
        data = redis.get(f"toko:order:{no_invoice.strip().upper()}")
        return json.loads(data) if data else None
    except Exception:
        return None


def ambil_semua_pesanan(limit_terakhir: int = 50) -> list:
    if not redis:
        return []
    try:
        lama_raw = redis.get("toko:pesanan")
        if lama_raw:
            lama_list = json.loads(lama_raw)
            for o in lama_list:
                simpan_satu_pesanan(o)
            redis.delete("toko:pesanan")

        idx_raw = redis.get("toko:order_index")
        idx_list = json.loads(idx_raw) if idx_raw else []
        hasil = []
        for inv in idx_list[-limit_terakhir:]:
            o = ambil_satu_pesanan(inv)
            if o:
                hasil.append(o)
        return hasil
    except Exception:
        return []


def jumlah_total_pesanan_hari_ini(tanggal_str: str) -> int:
    if not redis:
        return 0
    return int(redis.incr(f"toko:seq:{tanggal_str}"))


# --- FUNGSI MEMORI PERCAKAPAN ---
def ambil_riwayat_chat(chat_id: int) -> list:
    if not redis:
        return []
    try:
        data = redis.get(f"chat_history:{chat_id}")
        return json.loads(data) if data else []
    except Exception:
        return []


def simpan_riwayat_chat(chat_id: int, history: list):
    if not redis:
        return
    try:
        redis.set(f"chat_history:{chat_id}", json.dumps(history[-MAX_HISTORY:]))
    except Exception:
        pass


# --- PENGIRIM PESAN, FOTO, UNDUH GAMBAR & TOMBOL TELEGRAM ---
def pecah_pesan_rapi(text: str, batas: int = 3900) -> list:
    if len(text) <= batas:
        return [text or "..."]
    bagian = []
    sisa = text
    while len(sisa) > batas:
        potong_idx = sisa.rfind("\n", 0, batas)
        if potong_idx == -1:
            potong_idx = batas
        bagian.append(sisa[:potong_idx])
        sisa = sisa[potong_idx:].lstrip("\n")
    if sisa:
        bagian.append(sisa)
    return bagian


async def kirim_pesan_telegram(chat_id: int | str, text: str, reply_markup: dict = None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    potongan = pecah_pesan_rapi(text)
    async with httpx.AsyncClient() as http_client:
        for idx, bagian in enumerate(potongan):
            payload = {"chat_id": chat_id, "text": bagian}
            if reply_markup and idx == len(potongan) - 1:
                payload["reply_markup"] = reply_markup
            await http_client.post(url, json=payload)


async def kirim_foto_telegram(chat_id: int | str, file_id: str, caption: str, reply_markup: dict = None):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    payload = {
        "chat_id": chat_id,
        "photo": file_id,
        "caption": caption[:1024],
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient() as http_client:
        await http_client.post(url, json=payload)


async def unduh_foto_telegram(file_id: str) -> bytes | None:
    """Mengunduh file foto dari server Telegram untuk dianalisis oleh Gemini Vision."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as http_client:
            res_info = await http_client.get(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile",
                params={"file_id": file_id},
            )
            data_info = res_info.json()
            if not data_info.get("ok"):
                return None
            file_path = data_info["result"]["file_path"]
            res_file = await http_client.get(
                f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
            )
            return res_file.content
    except Exception:
        return None


async def analisis_bukti_transfer_ai(image_bytes: bytes, total_tagihan: int) -> str:
    """Menggunakan Gemini Vision untuk memindai nominal, bank, tanggal, dan penerima pada struk transfer."""
    if not gemini_client or not image_bytes:
        return "(Pemindaian OCR tidak tersedia, silakan cek gambar secara manual)"
    try:
        prompt_ocr = (
            f"Periksa gambar ini. Ini dikirim oleh pembeli sebagai bukti pembayaran untuk tagihan sebesar Rp{total_tagihan:,}.\n"
            "Ekstrak secara ringkas dalam 4 poin:\n"
            "1. Status Gambar: Apakah ini bukti transfer/pembayaran yang sah atau gambar lain?\n"
            "2. Bank/e-Wallet & Tanggal Transaksi:\n"
            "3. Nama Penerima / Rekening Tujuan:\n"
            f"4. Nominal Transfer: Sebutkan angkanya dan nyatakan apakah COCOK atau TIDAK COCOK dengan tagihan Rp{total_tagihan:,}."
        )
        response = gemini_client.models.generate_content(
            model="gemini-3.8-flash",
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                prompt_ocr,
            ],
        )
        return response.text.strip() if response.text else "(Gagal membaca teks pada struk)"
    except Exception as e:
        return f"(OCR dilewati: {str(e)[:80]})"


async def jawab_callback_telegram(callback_query_id: str, text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/answerCallbackQuery"
    async with httpx.AsyncClient() as http_client:
        await http_client.post(url, json={"callback_query_id": callback_query_id, "text": text})


async def edit_caption_telegram(chat_id: int | str, message_id: int, new_caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageCaption"
    async with httpx.AsyncClient() as http_client:
        await http_client.post(
            url,
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "caption": new_caption[:1024],
            },
        )


async def edit_teks_telegram(chat_id: int | str, message_id: int, new_text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/editMessageText"
    async with httpx.AsyncClient() as http_client:
        await http_client.post(
            url,
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": new_text[:4000],
            },
        )


async def kirim_status_mengetik(chat_id: int):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendChatAction"
    async with httpx.AsyncClient() as http_client:
        await http_client.post(url, json={"chat_id": chat_id, "action": "typing"})


def buat_keyboard_katalog() -> dict | None:
    katalog = ambil_katalog()
    if not katalog:
        return None
    tombol_baris = []
    daftar_nama = list(katalog.keys())
    for idx, nama in enumerate(daftar_nama[:20]):
        info = katalog[nama]
        ikon = "🟢" if info.get("stok", 0) > 0 else "🔴"
        label = f"{ikon} {nama} (Rp{info['harga']:,})"
        tombol_baris.append([{"text": label[:60], "callback_data": f"prod:{idx}"}])
    return {"inline_keyboard": tombol_baris}


# --- FUNGSI PEMBANTU PERHITUNGAN BERAT KURIR (JNE & J&T) ---
def hitung_berat_tagihan_kg(total_gram: int) -> int:
    if total_gram <= 1300:
        return 1
    sisa_gram = total_gram - 300
    return math.ceil(sisa_gram / 1000)


def cari_produk_di_katalog(katalog: dict, nama_dicari: str) -> str | None:
    for nama_asli in katalog:
        if nama_dicari.lower() == nama_asli.lower():
            return nama_asli
    for nama_asli in katalog:
        if nama_dicari.lower() in nama_asli.lower() or nama_asli.lower() in nama_dicari.lower():
            return nama_asli
    return None


# --- TOOLS UNTUK PELANGGAN & ADMIN ---
def cek_katalog_dan_stok(kata_kunci: str = "") -> str:
    """Mengecek daftar produk, harga, berat (gram), keterangan detail, ketersediaan foto, dan sisa stok di toko."""
    katalog = ambil_katalog()
    if not katalog:
        return "Katalog produk saat ini masih kosong."
    hasil = []
    for nama, info in katalog.items():
        if not kata_kunci or kata_kunci.lower() in nama.lower():
            status = f"Tersedia ({info['stok']} pcs)" if info["stok"] > 0 else "HABIS"
            ada_foto = "Ada foto" if info.get("photo_id") else "Belum ada foto"
            berat = info.get("berat_gram", 300)
            hasil.append(
                f"- {nama}: Rp{info['harga']:,} | Berat: {berat} gr | Stok: {status} | Foto: {ada_foto}\n"
                f"  Keterangan: {info.get('deskripsi', '-')}"
            )
    return "\n".join(hasil) if hasil else f"Produk '{kata_kunci}' tidak ditemukan di katalog."


def cek_kode_promo(kode_promo: str, subtotal_belanja: int) -> str:
    """Mengecek keabsahan kode promo/voucher dan menghitung besaran potongan diskon berdasarkan subtotal belanja."""
    promo_db = ambil_promo()
    kode = kode_promo.strip().upper()
    if kode not in promo_db:
        return f"Kode promo '{kode}' tidak ditemukan atau sudah tidak berlaku."
    info = promo_db[kode]
    if not info.get("aktif", True):
        return f"Kode promo '{kode}' sedang nonaktif."
    min_belanja = info.get("min_belanja", 0)
    if subtotal_belanja < min_belanja:
        return f"Kode promo '{kode}' membutuhkan minimal belanja Rp{min_belanja:,} (subtotal saat ini Rp{subtotal_belanja:,})."

    if info["tipe"] == "persen":
        diskon = int(subtotal_belanja * info["nilai"] / 100)
        maks = info.get("maks_potongan", 0)
        if maks > 0 and diskon > maks:
            diskon = maks
    else:
        diskon = min(info["nilai"], subtotal_belanja)

    return f"Kode promo '{kode}' VALID! Potongan diskon: Rp{diskon:,} ({info.get('keterangan', '-')})."


def hitung_ongkir_multi_item(
    items_json: str,
    tarif_per_kg: int,
    kurir: str = "J&T EZ",
) -> str:
    """Menghitung total berat (gram) gabungan dari satu atau banyak item, pembulatan kg kurir, dan total ongkir JNE Reguler / J&T EZ."""
    try:
        items = json.loads(items_json)
    except Exception:
        return "Format items_json tidak valid. Gunakan format JSON list objek produk dan jumlah."

    katalog = ambil_katalog()
    total_gram = 0
    rincian_berat = []

    for item in items:
        nama_p = item.get("produk", "")
        jml = max(1, int(item.get("jumlah", 1)))
        cocok = cari_produk_di_katalog(katalog, nama_p)
        berat_satuan = katalog[cocok].get("berat_gram", 300) if cocok else 300
        sub_gram = berat_satuan * jml
        total_gram += sub_gram
        rincian_berat.append(f"  • {cocok or nama_p} ({jml} pcs x {berat_satuan} gr) = {sub_gram} gr")

    berat_kg = hitung_berat_tagihan_kg(total_gram)
    total_ongkir = berat_kg * tarif_per_kg

    return (
        f"Rincian Perhitungan Ongkir ({kurir}):\n"
        + "\n".join(rincian_berat)
        + f"\n- Total Berat Keseluruhan: {total_gram} gram\n"
        f"- Berat Terhitung Kurir (toleransi 300 gr): {berat_kg} kg\n"
        f"- Tarif per kg: Rp{tarif_per_kg:,}\n"
        f"- Total Ongkos Kirim: Rp{total_ongkir:,}"
    )


def buat_pesanan_multi_item_dan_invoice(
    nama_pembeli: str,
    no_hp: str,
    alamat_lengkap: str,
    items_json: str,
    ongkir: int,
    kurir: str = "J&T EZ",
    kode_promo: str = "",
    catatan: str = "-",
    customer_chat_id: int = 0,
    antrean_notif_admin: list = None,
) -> str:
    """Membuat tagihan INVOICE resmi untuk satu atau banyak item produk sekaligus setelah pelanggan sepakat memesan."""
    if not redis:
        return "Sistem database sedang gangguan, silakan coba sesaat lagi."

    try:
        items_input = json.loads(items_json)
        if not isinstance(items_input, list) or not items_input:
            return "Daftar produk pesanan kosong."
    except Exception:
        return "Format daftar produk (items_json) tidak valid."

    katalog = ambil_katalog()
    items_final = []
    subtotal_produk = 0
    total_modal_hpp = 0
    total_gram = 0
    baris_item_invoice = []

    for it in items_input:
        nama_req = it.get("produk", "")
        jml = int(it.get("jumlah", 0))
        if jml <= 0:
            return f"Jumlah untuk produk '{nama_req}' minimal 1 pcs."

        produk_cocok = cari_produk_di_katalog(katalog, nama_req)
        if not produk_cocok:
            return f"Gagal membuat invoice: Produk '{nama_req}' tidak ditemukan di katalog."

        stok_saat_ini = katalog[produk_cocok]["stok"]
        if stok_saat_ini < jml:
            return f"Maaf, stok '{produk_cocok}' tidak mencukupi (sisa stok: {stok_saat_ini} pcs)."

        harga_satuan = katalog[produk_cocok]["harga"]
        modal_satuan = katalog[produk_cocok].get("modal_hpp", 0)
        berat_satuan = katalog[produk_cocok].get("berat_gram", 300)

        sub_harga = harga_satuan * jml
        sub_modal = modal_satuan * jml
        sub_gram = berat_satuan * jml

        subtotal_produk += sub_harga
        total_modal_hpp += sub_modal
        total_gram += sub_gram

        items_final.append({
            "produk": produk_cocok,
            "jumlah": jml,
            "harga_satuan": harga_satuan,
            "modal_satuan": modal_satuan,
            "subtotal": sub_harga,
        })
        baris_item_invoice.append(f"• {produk_cocok} x {jml} pcs (@Rp{harga_satuan:,}) = Rp{sub_harga:,}")

    diskon = 0
    info_promo_str = ""
    if kode_promo and kode_promo.strip():
        promo_db = ambil_promo()
        kode_up = kode_promo.strip().upper()
        if kode_up in promo_db and promo_db[kode_up].get("aktif", True):
            p_info = promo_db[kode_up]
            if subtotal_produk >= p_info.get("min_belanja", 0):
                if p_info["tipe"] == "persen":
                    diskon = int(subtotal_produk * p_info["nilai"] / 100)
                    maks = p_info.get("maks_potongan", 0)
                    if maks > 0 and diskon > maks:
                        diskon = maks
                else:
                    diskon = min(p_info["nilai"], subtotal_produk)
                info_promo_str = f"Diskon Voucher ({kode_up}): -Rp{diskon:,}\n"

    berat_kg = hitung_berat_tagihan_kg(total_gram)
    total_tagihan = max(0, subtotal_produk - diskon + ongkir)
    sekarang = waktu_wib()
    tgl_kode = sekarang.strftime("%Y%m%d")
    nomor_urut = jumlah_total_pesanan_hari_ini(tgl_kode)
    no_invoice = f"INV-{tgl_kode}-{nomor_urut:03d}"

    ringkasan_produk_str = ", ".join([f"{x['produk']} x{x['jumlah']}" for x in items_final])

    data_order = {
        "invoice": no_invoice,
        "tanggal": sekarang.strftime("%d-%m-%Y %H:%M WIB"),
        "tanggal_iso": sekarang.strftime("%Y-%m-%d"),
        "customer_chat_id": customer_chat_id,
        "pembeli": nama_pembeli,
        "hp": no_hp,
        "alamat": alamat_lengkap,
        "items": items_final,
        "ringkasan_produk": ringkasan_produk_str,
        "berat_total": f"{total_gram} gr ({berat_kg} kg)",
        "subtotal": subtotal_produk,
        "total_modal_hpp": total_modal_hpp,
        "kode_promo": kode_promo.strip().upper() if diskon > 0 else "",
        "diskon": diskon,
        "kurir": kurir,
        "ongkir": ongkir,
        "total": total_tagihan,
        "catatan": catatan,
        "status": "Menunggu Pembayaran",
        "no_resi": "",
        "stok_dipotong": False,
    }
    simpan_satu_pesanan(data_order)

    if antrean_notif_admin is not None:
        antrean_notif_admin.append(data_order)

    sop_pembayaran = ambil_sop_toko()
    return (
        f"INVOICE TAGIHAN PESANAN\n"
        f"No. Invoice: {no_invoice}\n"
        f"Tanggal: {data_order['tanggal']}\n"
        f"Nama Penerima: {nama_pembeli} ({no_hp})\n"
        f"Alamat Kirim: {alamat_lengkap}\n"
        f"----------------------------------\n"
        + "\n".join(baris_item_invoice)
        + f"\nSubtotal Produk: Rp{subtotal_produk:,}\n"
        f"{info_promo_str}"
        f"Total Berat Paket: {total_gram} gram (dihitung {berat_kg} kg)\n"
        f"Kurir & Ongkir ({kurir}): Rp{ongkir:,}\n"
        f"TOTAL TAGIHAN: Rp{total_tagihan:,}\n"
        f"Catatan: {catatan}\n"
        f"Status: Menunggu Pembayaran (Berlaku 1x24 jam)\n"
        f"----------------------------------\n"
        f"Instruksi Pembayaran:\n{sop_pembayaran}\n\n"
        f"Catatan: Stok akan diamankan setelah pembayaran dikonfirmasi Admin. Silakan kirimkan foto bukti transfer langsung di chat ini setelah membayar."
    )


def cek_status_dan_tracking_pesanan(no_invoice: str = "", customer_chat_id: int = 0) -> str:
    """Mengecek status pembayaran, nomor resi, dan pelacakan pengiriman paket milik pelanggan."""
    target = None
    if no_invoice:
        target = ambil_satu_pesanan(no_invoice)
    if not target:
        daftar = ambil_semua_pesanan(30)
        if no_invoice:
            for o in reversed(daftar):
                if no_invoice.strip().lower() in o["invoice"].lower():
                    target = o
                    break
        elif customer_chat_id:
            for o in reversed(daftar):
                if o.get("customer_chat_id") == customer_chat_id:
                    target = o
                    break

    if not target:
        return "Data pesanan/invoice tidak ditemukan. Pastikan nomor invoice sudah benar (contoh: INV-20261202-001)."

    resi = target.get("no_resi", "")
    kurir = target.get("kurir", "Ekspedisi")
    ringkasan_item = target.get("ringkasan_produk") or f"{target.get('produk', '-')} x {target.get('jumlah', 1)}"

    info_dasar = (
        f"DETAIL STATUS PESANAN:\n"
        f"• No. Invoice: {target['invoice']}\n"
        f"• Tanggal Order: {target['tanggal']}\n"
        f"• Penerima: {target['pembeli']}\n"
        f"• Item: {ringkasan_item} (Total: Rp{target['total']:,})\n"
        f"• Status: {target['status']}\n"
        f"• Kurir: {kurir}\n"
        f"• Nomor Resi: {resi if resi else 'Belum diterbitkan (menunggu pengiriman)'}"
    )

    if resi:
        hasil_lacak = cari_di_internet(f"cek resi {kurir} {resi}")
        info_dasar += f"\n\nHasil Pencarian Tracking ({kurir} - {resi}):\n{hasil_lacak}"

    return info_dasar


def batalkan_pesanan_belum_bayar(no_invoice: str, customer_chat_id: int = 0) -> str:
    """Membatalkan pesanan milik pelanggan yang masih berstatus Menunggu Pembayaran."""
    daftar = ambil_semua_pesanan(30)
    for o in reversed(daftar):
        cocok_inv = (no_invoice and no_invoice.strip().lower() in o["invoice"].lower())
        cocok_user = (not no_invoice and customer_chat_id and o.get("customer_chat_id") == customer_chat_id)
        if cocok_inv or cocok_user:
            if o["status"] == "Menunggu Pembayaran":
                o["status"] = "Dibatalkan Pembeli"
                simpan_satu_pesanan(o)
                return f"Pesanan {o['invoice']} berhasil dibatalkan."
            else:
                return f"Pesanan {o['invoice']} tidak dapat dibatalkan karena statusnya sudah '{o['status']}'."
    return "Invoice yang dapat dibatalkan tidak ditemukan."


def cari_di_internet(kata_kunci: str) -> str:
    """Mencari estimasi ongkos kirim ekspedisi JNE/J&T, pelacakan resi, atau informasi terbaru melalui DuckDuckGo."""
    try:
        hasil = []
        with DDGS() as ddgs:
            for r in ddgs.text(kata_kunci, region="id-id", max_results=4):
                hasil.append(f"- {r.get('title')}: {r.get('body')}")
        return "\n".join(hasil) if hasil else "Tidak ada hasil ditemukan."
    except Exception as e:
        return f"Gagal mencari: {str(e)}"


# --- TOOLS KHUSUS ADMIN (PEMILIK TOKO) ---
def atur_produk_dan_stok(
    nama_produk: str,
    harga: int,
    stok: int,
    modal_hpp: int = 0,
    berat_gram: int = 300,
    deskripsi: str = "-",
    photo_id: str = "",
) -> str:
    """[KHUSUS ADMIN] Menambah produk baru atau memperbarui harga jual, harga modal (HPP), stok, berat (gram), keterangan, dan ID foto produk."""
    katalog = ambil_katalog()
    produk_lama = katalog.get(nama_produk, {})
    foto_final = photo_id if photo_id else produk_lama.get("photo_id", "")
    deskripsi_final = deskripsi if deskripsi != "-" else produk_lama.get("deskripsi", "-")
    berat_final = berat_gram if berat_gram > 0 else produk_lama.get("berat_gram", 300)
    modal_final = modal_hpp if modal_hpp > 0 else produk_lama.get("modal_hpp", 0)

    katalog[nama_produk] = {
        "harga": harga,
        "modal_hpp": modal_final,
        "stok": stok,
        "berat_gram": berat_final,
        "deskripsi": deskripsi_final,
        "photo_id": foto_final,
    }
    simpan_katalog(katalog)
    status_foto = "Terpasang" if foto_final else "Belum ada"
    return (
        f"Katalog diperbarui:\n"
        f"• Produk: {nama_produk}\n"
        f"• Harga Jual: Rp{harga:,} (Modal HPP: Rp{modal_final:,})\n"
        f"• Stok: {stok} pcs\n"
        f"• Berat: {berat_final} gram\n"
        f"• Keterangan: {deskripsi_final}\n"
        f"• Foto: {status_foto}"
    )


def hapus_produk_katalog(nama_produk: str) -> str:
    """[KHUSUS ADMIN] Menghapus produk dari katalog toko."""
    katalog = ambil_katalog()
    cocok = cari_produk_di_katalog(katalog, nama_produk)
    if cocok:
        del katalog[cocok]
        simpan_katalog(katalog)
        if redis:
            redis.hdel("toko:stok_atomik", cocok)
        return f"Produk '{cocok}' berhasil dihapus dari katalog."
    return f"Produk '{nama_produk}' tidak ditemukan."


def atur_kode_promo(
    kode_promo: str,
    tipe: str = "nominal",
    nilai: int = 0,
    min_belanja: int = 0,
    maks_potongan: int = 0,
    aktif: bool = True,
    keterangan: str = "-",
) -> str:
    """[KHUSUS ADMIN] Membuat atau mengubah kode voucher promo toko. tipe: 'nominal' (potongan rupiah) atau 'persen' (potongan %)."""
    promo_db = ambil_promo()
    kode = kode_promo.strip().upper()
    promo_db[kode] = {
        "tipe": tipe.lower(),
        "nilai": nilai,
        "min_belanja": min_belanja,
        "maks_potongan": maks_potongan,
        "aktif": aktif,
        "keterangan": keterangan,
    }
    simpan_promo(promo_db)
    satuan = f"{nilai}%" if tipe.lower() == "persen" else f"Rp{nilai:,}"
    status = "AKTIF" if aktif else "NONAKTIF"
    return f"Kode Promo '{kode}' ({status}) disimpan: Diskon {satuan}, Min. Belanja Rp{min_belanja:,}."


def atur_tarif_ongkir(aturan_ongkir: str) -> str:
    """[KHUSUS ADMIN] Menyimpan daftar tarif per kg kurir JNE Reguler & J&T EZ, kota asal pengiriman, dan syarat gratis ongkir."""
    if redis:
        redis.set("toko:ongkir", aturan_ongkir)
    return "Aturan dan daftar tarif ongkir JNE & J&T berhasil disimpan!"


def simpan_sop_dan_rekening(info_toko: str) -> str:
    """[KHUSUS ADMIN] Menyimpan SOP toko, nomor rekening transfer, jam operasional, dan kebijakan retur."""
    if redis:
        redis.set("toko:sop", info_toko)
    return "SOP toko dan informasi pembayaran berhasil disimpan."


def cek_rekap_pesanan(jumlah_terakhir: int = 10) -> str:
    """[KHUSUS ADMIN] Melihat daftar pesanan pelanggan terbaru beserta status pembayaran dan resi."""
    terbaru = ambil_semua_pesanan(jumlah_terakhir)
    if not terbaru:
        return "Belum ada pesanan masuk."
    baris = []
    for o in terbaru:
        info_resi = f" | Resi: {o['no_resi']}" if o.get("no_resi") else ""
        item_str = o.get("ringkasan_produk") or f"{o.get('produk', '-')} x{o.get('jumlah', 1)}"
        baris.append(
            f"• {o['invoice']} [{o['status']}{info_resi}] - {o['pembeli']} | {item_str} | Total: Rp{o['total']:,}"
        )
    return "\n".join(baris)


def buat_laporan_laba_bersih(filter_tanggal: str = "") -> str:
    """[KHUSUS ADMIN] Menghitung laporan keuangan terperinci (Omzet Produk, Total Ongkir Kurir, Modal HPP, Diskon, dan Estimasi Laba Bersih)."""
    daftar = ambil_semua_pesanan(200)
    jumlah_transaksi = 0
    total_omzet_kotor = 0
    total_ongkir = 0
    total_diskon = 0
    total_hpp = 0

    for o in daftar:
        if not any(st in o.get("status", "") for st in ["LUNAS", "DIKIRIM", "SELESAI"]):
            continue
        if filter_tanggal and filter_tanggal not in o.get("tanggal_iso", "") and filter_tanggal not in o.get("tanggal", ""):
            continue
        jumlah_transaksi += 1
        total_omzet_kotor += o.get("total", 0)
        total_ongkir += o.get("ongkir", 0)
        total_diskon += o.get("diskon", 0)
        total_hpp += o.get("total_modal_hpp", 0)

    pendapatan_produk_bersih = total_omzet_kotor - total_ongkir
    laba_bersih = pendapatan_produk_bersih - total_hpp
    periode = filter_tanggal if filter_tanggal else "Seluruh Riwayat Tercatat"

    return (
        f"📊 LAPORAN KEUANGAN & LABA BERSIH TOKO\n"
        f"Periode: {periode}\n"
        f"----------------------------------\n"
        f"• Transaksi Lunas: {jumlah_transaksi} pesanan\n"
        f"• Total Uang Masuk (Produk + Ongkir): Rp{total_omzet_kotor:,}\n"
        f"• Titipan Ongkos Kirim Kurir: Rp{total_ongkir:,}\n"
        f"• Total Potongan Voucher/Diskon: Rp{total_diskon:,}\n"
        f"• Omzet Penjualan Produk Bersih: Rp{pendapatan_produk_bersih:,}\n"
        f"• Total Modal Barang (HPP): Rp{total_hpp:,}\n"
        f"----------------------------------\n"
        f"💰 ESTIMASI LABA BERSIH: Rp{laba_bersih:,}"
    )


def update_resi_pengiriman(no_invoice: str, no_resi: str, kurir: str = "") -> str:
    """[KHUSUS ADMIN] Memperbarui nomor resi pengiriman pada suatu invoice dan menandai pesanan telah dikirim."""
    o = ambil_satu_pesanan(no_invoice)
    if not o:
        for item in reversed(ambil_semua_pesanan(50)):
            if item["invoice"].strip().lower() == no_invoice.strip().lower():
                o = item
                break
    if not o:
        return f"Nomor invoice '{no_invoice}' tidak ditemukan."

    if kurir:
        o["kurir"] = kurir
    o["no_resi"] = no_resi.strip()
    o["status"] = f"DIKIRIM ({o['kurir']} - Resi: {no_resi.strip()})"
    simpan_satu_pesanan(o)
    item_str = o.get("ringkasan_produk") or f"{o.get('produk', '-')} x {o.get('jumlah', 1)} pcs"
    return (
        f"SUKSES_UPDATE_RESI|{o.get('customer_chat_id', 0)}|{o['invoice']}|{o['pembeli']}|"
        f"{item_str}|{o['kurir']}|{no_resi.strip()}"
    )


# --- EKSEKUSI GROQ FALLBACK ---
def tanya_groq(
    system_prompt: str,
    riwayat: list,
    user_text: str,
    is_admin: bool,
    chat_id: int,
    nama_user: str,
    notifikasi_resi_pelanggan: list,
    antrean_notif_admin: list,
    antrean_eskalasi_admin: list,
) -> str:
    messages = [{"role": "system", "content": system_prompt}]
    for p in riwayat:
        messages.append({"role": "assistant" if p["role"] == "model" else "user", "content": p["text"]})
    messages.append({"role": "user", "content": user_text})

    model_aktif = []
    try:
        for m in groq_client.models.list().data:
            if not any(x in m.id.lower() for x in ["whisper", "guard", "tts", "audio", "vision"]):
                model_aktif.append(m.id)
    except Exception:
        pass
    model_aktif.sort(key=lambda x: 0 if any(k in x.lower() for k in ["70b", "llama-4", "qwen"]) else 1)

    tools_schema = [
        {
            "type": "function",
            "function": {
                "name": "cek_katalog_dan_stok",
                "description": "Mengecek produk, harga, berat (gram), keterangan detail, dan sisa stok toko.",
                "parameters": {"type": "object", "properties": {"kata_kunci": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "cek_kode_promo",
                "description": "Mengecek validitas dan potongan diskon dari kode voucher promo.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kode_promo": {"type": "string"},
                        "subtotal_belanja": {"type": "integer"},
                    },
                    "required": ["kode_promo", "subtotal_belanja"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "hitung_ongkir_multi_item",
                "description": "Menghitung total berat (gram) gabungan dari satu atau banyak produk, pembulatan kg kurir, dan ongkir JNE Reguler / J&T EZ.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items_json": {"type": "string"},
                        "tarif_per_kg": {"type": "integer"},
                        "kurir": {"type": "string"},
                    },
                    "required": ["items_json", "tarif_per_kg"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "buat_pesanan_multi_item_dan_invoice",
                "description": "Membuat tagihan invoice resmi untuk satu atau banyak item produk sekaligus.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "nama_pembeli": {"type": "string"},
                        "no_hp": {"type": "string"},
                        "alamat_lengkap": {"type": "string"},
                        "items_json": {"type": "string"},
                        "ongkir": {"type": "integer"},
                        "kurir": {"type": "string"},
                        "kode_promo": {"type": "string"},
                        "catatan": {"type": "string"},
                    },
                    "required": ["nama_pembeli", "no_hp", "alamat_lengkap", "items_json", "ongkir", "kurir"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "cek_status_dan_tracking_pesanan",
                "description": "Mengecek status pembayaran, nomor resi, dan pelacakan pengiriman paket.",
                "parameters": {"type": "object", "properties": {"no_invoice": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "batalkan_pesanan_belum_bayar",
                "description": "Membatalkan pesanan pelanggan yang masih Menunggu Pembayaran.",
                "parameters": {"type": "object", "properties": {"no_invoice": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "hubungi_admin_manusia",
                "description": "Meneruskan pertanyaan, komplain, atau permintaan negosiasi pelanggan ke pemilik toko (Admin).",
                "parameters": {
                    "type": "object",
                    "properties": {"ringkasan_pesan": {"type": "string"}},
                    "required": ["ringkasan_pesan"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "cari_di_internet",
                "description": "Mencari estimasi tarif ongkir ekspedisi JNE/J&T atau informasi di internet.",
                "parameters": {
                    "type": "object",
                    "properties": {"kata_kunci": {"type": "string"}},
                    "required": ["kata_kunci"],
                },
            },
        },
    ]

    if is_admin:
        tools_schema.extend([
            {
                "type": "function",
                "function": {
                    "name": "atur_produk_dan_stok",
                    "description": "Menambah atau mengubah harga, modal_hpp, stok, berat_gram, deskripsi, dan photo_id produk.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "nama_produk": {"type": "string"},
                            "harga": {"type": "integer"},
                            "stok": {"type": "integer"},
                            "modal_hpp": {"type": "integer"},
                            "berat_gram": {"type": "integer"},
                            "deskripsi": {"type": "string"},
                            "photo_id": {"type": "string"},
                        },
                        "required": ["nama_produk", "harga", "stok"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "hapus_produk_katalog",
                    "description": "Menghapus produk dari katalog.",
                    "parameters": {
                        "type": "object",
                        "properties": {"nama_produk": {"type": "string"}},
                        "required": ["nama_produk"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "atur_kode_promo",
                    "description": "Membuat atau mengubah kode promo/voucher.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "kode_promo": {"type": "string"},
                            "tipe": {"type": "string"},
                            "nilai": {"type": "integer"},
                            "min_belanja": {"type": "integer"},
                            "maks_potongan": {"type": "integer"},
                            "aktif": {"type": "boolean"},
                            "keterangan": {"type": "string"},
                        },
                        "required": ["kode_promo", "tipe", "nilai"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "atur_tarif_ongkir",
                    "description": "Menyimpan daftar tarif ongkir JNE & J&T dan aturan gratis ongkir.",
                    "parameters": {
                        "type": "object",
                        "properties": {"aturan_ongkir": {"type": "string"}},
                        "required": ["aturan_ongkir"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "simpan_sop_dan_rekening",
                    "description": "Menyimpan SOP toko dan nomor rekening pembayaran.",
                    "parameters": {
                        "type": "object",
                        "properties": {"info_toko": {"type": "string"}},
                        "required": ["info_toko"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "cek_rekap_pesanan",
                    "description": "Melihat daftar pesanan masuk.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "buat_laporan_laba_bersih",
                    "description": "Menghitung laporan keuangan omzet produk, ongkir, modal HPP, dan laba bersih.",
                    "parameters": {"type": "object", "properties": {"filter_tanggal": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "update_resi_pengiriman",
                    "description": "Memperbarui nomor resi pengiriman pada suatu invoice.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "no_invoice": {"type": "string"},
                            "no_resi": {"type": "string"},
                            "kurir": {"type": "string"},
                        },
                        "required": ["no_invoice", "no_resi"],
                    },
                },
            },
        ])

    for nama_model in model_aktif[:3]:
        try:
            response = groq_client.chat.completions.create(
                model=nama_model,
                messages=messages,
                tools=tools_schema,
                tool_choice="auto",
                temperature=0.4,
            )
            msg = response.choices[0].message
            if msg.tool_calls:
                messages.append(msg)
                for tc in msg.tool_calls:
                    fn = tc.function.name
                    args = json.loads(tc.function.arguments or "{}")
                    if fn == "cek_katalog_dan_stok":
                        res = cek_katalog_dan_stok(args.get("kata_kunci", ""))
                    elif fn == "cek_kode_promo":
                        res = cek_kode_promo(**args)
                    elif fn == "hitung_ongkir_multi_item":
                        res = hitung_ongkir_multi_item(**args)
                    elif fn == "buat_pesanan_multi_item_dan_invoice":
                        args["customer_chat_id"] = chat_id
                        args["antrean_notif_admin"] = antrean_notif_admin
                        res = buat_pesanan_multi_item_dan_invoice(**args)
                    elif fn == "cek_status_dan_tracking_pesanan":
                        res = cek_status_dan_tracking_pesanan(args.get("no_invoice", ""), chat_id)
                    elif fn == "batalkan_pesanan_belum_bayar":
                        res = batalkan_pesanan_belum_bayar(args.get("no_invoice", ""), chat_id)
                    elif fn == "hubungi_admin_manusia":
                        antrean_eskalasi_admin.append((chat_id, nama_user, args.get("ringkasan_pesan", user_text)))
                        res = "Pesan telah diteruskan ke Admin toko. Admin akan segera membalas langsung di chat ini."
                    elif fn == "cari_di_internet":
                        res = cari_di_internet(args.get("kata_kunci", ""))
                    elif fn == "atur_produk_dan_stok" and is_admin:
                        res = atur_produk_dan_stok(**args)
                    elif fn == "hapus_produk_katalog" and is_admin:
                        res = hapus_produk_katalog(**args)
                    elif fn == "atur_kode_promo" and is_admin:
                        res = atur_kode_promo(**args)
                    elif fn == "atur_tarif_ongkir" and is_admin:
                        res = atur_tarif_ongkir(**args)
                    elif fn == "simpan_sop_dan_rekening" and is_admin:
                        res = simpan_sop_dan_rekening(**args)
                    elif fn == "cek_rekap_pesanan" and is_admin:
                        res = cek_rekap_pesanan()
                    elif fn == "buat_laporan_laba_bersih" and is_admin:
                        res = buat_laporan_laba_bersih(args.get("filter_tanggal", ""))
                    elif fn == "update_resi_pengiriman" and is_admin:
                        raw_res = update_resi_pengiriman(**args)
                        if raw_res.startswith("SUKSES_UPDATE_RESI|"):
                            bagian = raw_res.split("|")
                            if bagian[1] and bagian[1] != "0":
                                notifikasi_resi_pelanggan.append((bagian[1], bagian[2], bagian[3], bagian[4], bagian[5], bagian[6]))
                            res = f"Resi {bagian[6]} ({bagian[5]}) untuk {bagian[2]} berhasil disimpan dan dikirim ke pelanggan!"
                        else:
                            res = raw_res
                    else:
                        res = "Akses ditolak."
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(res)})

                second = groq_client.chat.completions.create(
                    model=nama_model, messages=messages, temperature=0.4
                )
                return second.choices[0].message.content
            return msg.content
        except Exception:
            continue
    raise RuntimeError("Fallback Groq gagal merespons.")


# --- ENDPOINT HEALTH CHECK & AUTO-SETUP WEBHOOK (/setup) ---
@app.get("/")
async def health_check():
    return {
        "status": "Bot CS & Manajer Toko Online Aktif",
        "admin_terdaftar": bool(ADMIN_CHAT_ID),
        "database_redis": "Terhubung" if redis else "Belum dikonfigurasi",
        "ai_utama_gemini": "Aktif" if gemini_client else "Belum dikonfigurasi",
        "ai_cadangan_groq": "Aktif" if groq_client else "Belum dikonfigurasi",
        "petunjuk": "Buka /setup di browser untuk mendaftarkan webhook Telegram secara otomatis.",
    }


@app.get("/setup")
@app.post("/setup")
async def auto_setup_webhook(request: Request):
    """Endpoint 1-klik untuk mendeteksi domain Vercel secara otomatis, memeriksa variabel lingkungan, dan menghubungkan webhook Telegram."""
    status_env = {
        "TELEGRAM_TOKEN": bool(TELEGRAM_TOKEN),
        "ADMIN_CHAT_ID": bool(ADMIN_CHAT_ID),
        "GEMINI_API_KEY": bool(GEMINI_API_KEY),
        "GROQ_API_KEY": bool(GROQ_API_KEY),
        "UPSTASH_REDIS_REST_URL": bool(UPSTASH_URL),
        "UPSTASH_REDIS_REST_TOKEN": bool(UPSTASH_TOKEN),
    }
    variabel_kurang = [k for k, v in status_env.items() if not v]

    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or os.environ.get("VERCEL_URL", "")
    proto = request.headers.get("x-forwarded-proto", "https")
    if host.startswith("http"):
        base_url = host.rstrip("/")
    else:
        base_url = f"{proto}://{host}".rstrip("/")
    webhook_url = f"{base_url}/webhook"

    if not TELEGRAM_TOKEN:
        html_gagal = f"""
        <html><body style="font-family:sans-serif;max-width:620px;margin:40px auto;padding:20px;line-height:1.6;">
            <h2 style="color:#d93025;">❌ Setup Belum Lengkap: TELEGRAM_TOKEN Kosong</h2>
            <p>Silakan buka dashboard <b>Vercel &gt; Settings &gt; Environment Variables</b>, tambahkan variabel berikut, lalu lakukan <b>Redeploy</b>:</p>
            <ul>{''.join(f'<li><b>{k}</b>: {"✅ Terisi" if v else "❌ Belum diisi"}</li>' for k, v in status_env.items())}</ul>
        </body></html>
        """
        return HTMLResponse(content=html_gagal, status_code=400)

    async with httpx.AsyncClient(timeout=15.0) as http_client:
        res_wh = await http_client.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/setWebhook",
            json={"url": webhook_url, "drop_pending_updates": True},
        )
        data_wh = res_wh.json()

        res_me = await http_client.get(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getMe")
        data_me = res_me.json()
        bot_username = data_me.get("result", {}).get("username", "BotAnda")

        await http_client.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/setMyCommands",
            json={
                "commands": [
                    {"command": "start", "description": "Mulai / Tampilkan Menu Utama"},
                    {"command": "katalog", "description": "Lihat Katalog Produk & Stok"},
                    {"command": "pesanan", "description": "[Admin] Rekap Pesanan Masuk"},
                    {"command": "laporan", "description": "[Admin] Laporan Laba Bersih"},
                    {"command": "reset", "description": "Reset Sesi Percakapan"},
                ]
            },
        )

    sukses_wh = data_wh.get("ok", False)
    warna_judul = "#188038" if (sukses_wh and not variabel_kurang) else "#e37400"
    judul_status = "✅ Bot CS Toko Online Berhasil Terhubung!" if sukses_wh else "⚠️ Gagal Mendaftarkan Webhook"

    peringatan_env = ""
    if variabel_kurang:
        peringatan_env = (
            f"<div style='background:#fef7e0;border-left:4px solid #f9ab00;padding:12px;margin:16px 0;'>"
            f"<b>Catatan:</b> Variabel berikut belum diisi di Vercel: <b>{', '.join(variabel_kurang)}</b>. "
            f"Pastikan seluruhnya terisi agar database, AI utama/cadangan, dan akses Admin berfungsi penuh.</div>"
        )

    html_hasil = f"""
    <html>
    <head><title>Setup Bot CS Toko Online AI</title></head>
    <body style="font-family:sans-serif;max-width:650px;margin:40px auto;padding:24px;line-height:1.6;color:#202124;">
        <h2 style="color:{warna_judul};">{judul_status}</h2>
        <p>Server Vercel Anda telah terhubung secara otomatis ke Telegram Bot API.</p>
        {peringatan_env}
        <div style="background:#f8f9fa;border:1px solid #dadce0;border-radius:8px;padding:16px;margin:16px 0;">
            <p style="margin:4px 0;"><b>Bot Telegram:</b> <a href="https://t.me/{bot_username}" target="_blank">@{bot_username}</a></p>
            <p style="margin:4px 0;"><b>Webhook URL Terdaftar:</b> <code>{webhook_url}</code></p>
            <p style="margin:4px 0;"><b>Respon Telegram:</b> <code>{data_wh.get('description', '-')}</code></p>
        </div>
        <h3>Status Koneksi Layanan:</h3>
        <ul>
            {''.join(f'<li><b>{k}</b>: {"✅ Aktif" if v else "❌ Belum diisi"}</li>' for k, v in status_env.items())}
        </ul>
        <p style="margin-top:20px;">
            <a href="https://t.me/{bot_username}" style="background:#0088cc;color:white;padding:10px 18px;text-decoration:none;border-radius:6px;font-weight:bold;">
                Buka Bot @{bot_username} di Telegram &rarr;
            </a>
        </p>
    </body>
    </html>
    """
    return HTMLResponse(content=html_hasil)


# --- ENDPOINT WEBHOOK UTAMA TELEGRAM ---
@app.post("/")
@app.post("/webhook")
@app.post("/api/index")
async def telegram_webhook(request: Request):
    data = await request.json()

    if "callback_query" in data:
        cb = data["callback_query"]
        cb_id = cb["id"]
        cb_data = cb.get("data", "")
        from_id = str(cb["from"]["id"])
        msg_obj = cb.get("message", {})
        msg_id = msg_obj.get("message_id")
        old_caption = msg_obj.get("caption", "")
        old_text = msg_obj.get("text", "")

        if ":" in cb_data:
            aksi, param = cb_data.split(":", 1)

            if aksi == "prod":
                katalog = ambil_katalog()
                daftar_nama = list(katalog.keys())
                try:
                    idx = int(param)
                    if 0 <= idx < len(daftar_nama):
                        nama_p = daftar_nama[idx]
                        info_p = katalog[nama_p]
                        status_stok = f"Tersedia ({info_p['stok']} pcs)" if info_p["stok"] > 0 else "HABIS"
                        detail_teks = (
                            f"🛍️ {nama_p}\n"
                            f"• Harga: Rp{info_p['harga']:,}\n"
                            f"• Berat: {info_p.get('berat_gram', 300)} gram\n"
                            f"• Stok: {status_stok}\n"
                            f"• Keterangan: {info_p.get('deskripsi', '-')}\n\n"
                            f"Tertarik memesan produk ini Kak? Ketik jumlah yang diinginkan atau tambahkan produk lain ya!"
                        )
                        await jawab_callback_telegram(cb_id, f"Menampilkan {nama_p}")
                        if info_p.get("photo_id"):
                            await kirim_foto_telegram(from_id, info_p["photo_id"], detail_teks)
                        else:
                            await kirim_pesan_telegram(from_id, detail_teks)
                    else:
                        await jawab_callback_telegram(cb_id, "Produk tidak ditemukan.")
                except Exception:
                    await jawab_callback_telegram(cb_id, "Gagal memuat produk.")
                return {"ok": True}

            if aksi == "terima":
                target_o = ambil_satu_pesanan(param)
                if target_o:
                    target_o["status"] = f"SELESAI (Diterima Pelanggan {waktu_wib().strftime('%d-%m-%Y')})"
                    simpan_satu_pesanan(target_o)
                    await jawab_callback_telegram(cb_id, "Terima kasih! Pesanan ditandai Selesai.")
                    await edit_teks_telegram(
                        from_id,
                        msg_id,
                        f"{old_text}\n\n✅ Pesanan telah dikonfirmasi diterima pada {waktu_wib().strftime('%d-%m-%Y %H:%M WIB')}. Terima kasih telah berbelanja!",
                    )
                    if ADMIN_CHAT_ID:
                        item_str = target_o.get("ringkasan_produk") or f"{target_o.get('produk', '-')} x{target_o.get('jumlah', 1)}"
                        await kirim_pesan_telegram(
                            ADMIN_CHAT_ID,
                            f"✅ PESANAN SELESAI!\nPelanggan {target_o['pembeli']} telah mengonfirmasi paket {target_o['invoice']} ({item_str}) sudah diterima dengan baik.",
                        )
                return {"ok": True}

            if ADMIN_CHAT_ID and from_id == ADMIN_CHAT_ID and aksi in ["lunas", "tolak"]:
                target_order = ambil_satu_pesanan(param)
                if target_order:
                    if aksi == "lunas":
                        log_stok = []
                        if not target_order.get("stok_dipotong", False):
                            daftar_item = target_order.get("items") or [
                                {"produk": target_order.get("produk", ""), "jumlah": target_order.get("jumlah", 1)}
                            ]
                            for it in daftar_item:
                                nama_prod = it["produk"]
                                jml = it["jumlah"]
                                berhasil, sisa_stok = potong_stok_atomik(nama_prod, jml)
                                if berhasil:
                                    log_stok.append(f"- {nama_prod}: -{jml} (sisa {sisa_stok} pcs)")
                                else:
                                    log_stok.append(f"⚠️ Stok {nama_prod} sisa {sisa_stok} pcs (kurang dari {jml} pcs)!")
                            target_order["stok_dipotong"] = True

                        target_order["status"] = "LUNAS (Sedang Dikemas)"
                        simpan_satu_pesanan(target_order)

                        await jawab_callback_telegram(cb_id, f"✅ {param} LUNAS & Stok diperbarui!")
                        ringkasan_stok_txt = "\n".join(log_stok)
                        await edit_caption_telegram(
                            ADMIN_CHAT_ID,
                            msg_id,
                            f"{old_caption}\n\n✅ STATUS: LUNAS ({waktu_wib().strftime('%d-%m-%Y %H:%M WIB')})\n{ringkasan_stok_txt}",
                        )
                        if target_order.get("customer_chat_id"):
                            item_str = target_order.get("ringkasan_produk") or f"{target_order.get('produk')} x {target_order.get('jumlah')} pcs"
                            await kirim_pesan_telegram(
                                target_order["customer_chat_id"],
                                f"🎉 Terima kasih Kak {target_order['pembeli']}!\n"
                                f"Pembayaran untuk nomor invoice {param} sebesar Rp{target_order['total']:,} telah kami konfirmasi LUNAS.\n"
                                f"Pesanan ({item_str}) sedang kami kemas dan akan segera dikirim via {target_order['kurir']}. "
                                "Nomor resi akan otomatis kami kirimkan di chat ini setelah paket diserahkan ke kurir.",
                            )
                    elif aksi == "tolak":
                        target_order["status"] = "Bukti Transfer Ditolak"
                        simpan_satu_pesanan(target_order)
                        await jawab_callback_telegram(cb_id, f"❌ Bukti transfer {param} ditolak.")
                        await edit_caption_telegram(
                            ADMIN_CHAT_ID,
                            msg_id,
                            f"{old_caption}\n\n❌ STATUS: BUKTI TRANSFER DITOLAK",
                        )
                        if target_order.get("customer_chat_id"):
                            await kirim_pesan_telegram(
                                target_order["customer_chat_id"],
                                f"Mohon maaf Kak {target_order['pembeli']}, bukti transfer untuk invoice {param} belum dapat kami verifikasi (gambar kurang jelas atau nominal belum sesuai).\n"
                                "Silakan kirimkan ulang foto bukti transfer yang valid ya Kak.",
                            )
                else:
                    await jawab_callback_telegram(cb_id, "Data invoice tidak ditemukan.")
        return {"ok": True}

    if "message" not in data:
        return {"ok": True}

    message = data["message"]
    chat_id = message["chat"]["id"]
    nama_user = message["from"].get("first_name", "Kak")
    is_admin = (ADMIN_CHAT_ID != "" and str(chat_id) == ADMIN_CHAT_ID)

    user_text = (message.get("text") or message.get("caption") or "").strip()
    incoming_photo_id = ""
    if "photo" in message and message["photo"]:
        incoming_photo_id = message["photo"][-1]["file_id"]

    if not user_text and not incoming_photo_id:
        return {"ok": True}

    if is_admin and "reply_to_message" in message:
        replied = message["reply_to_message"]
        teks_asli = replied.get("text") or replied.get("caption") or ""
        match_id = re.search(r"\[CHAT_ID:(\d+)\]", teks_asli)
        if match_id:
            target_cust_id = int(match_id.group(1))
            if incoming_photo_id:
                await kirim_foto_telegram(
                    target_cust_id,
                    incoming_photo_id,
                    f"💬 Pesan dari Admin Toko:\n{user_text}" if user_text else "💬 Lampiran dari Admin Toko",
                )
            else:
                await kirim_pesan_telegram(target_cust_id, f"💬 Admin Toko:\n{user_text}")
            await kirim_pesan_telegram(chat_id, f"✅ Balasan Anda telah diteruskan ke pelanggan (ID: {target_cust_id}).")
            return {"ok": True}

    if incoming_photo_id:
        if is_admin:
            user_text = (
                f"{user_text}\n\n[SISTEM: Admin melampirkan foto produk dengan photo_id='{incoming_photo_id}'. "
                "Gunakan parameter photo_id ini saat memanggil `atur_produk_dan_stok`.]"
            )
        else:
            daftar_pesanan = ambil_semua_pesanan(30)
            invoice_belum_bayar = None
            invoice_sudah_bayar = None

            for o in reversed(daftar_pesanan):
                if o.get("customer_chat_id") == chat_id:
                    st = o.get("status", "")
                    if not invoice_belum_bayar and any(x in st for x in ["Menunggu Pembayaran", "Menunggu Verifikasi", "Ditolak"]):
                        invoice_belum_bayar = o
                    elif not invoice_sudah_bayar and any(x in st for x in ["LUNAS", "DIKIRIM", "SELESAI"]):
                        invoice_sudah_bayar = o

            if ADMIN_CHAT_ID:
                if invoice_belum_bayar:
                    await kirim_status_mengetik(chat_id)
                    no_inv = invoice_belum_bayar["invoice"]
                    item_str = invoice_belum_bayar.get("ringkasan_produk") or f"{invoice_belum_bayar.get('produk')} x {invoice_belum_bayar.get('jumlah')} pcs"

                    img_bytes = await unduh_foto_telegram(incoming_photo_id)
                    hasil_ocr = await analisis_bukti_transfer_ai(img_bytes, invoice_belum_bayar["total"])

                    caption_admin = (
                        f"💳 BUKTI TRANSFER MASUK! [CHAT_ID:{chat_id}]\n"
                        f"No. Invoice: {no_inv}\n"
                        f"Pembeli: {invoice_belum_bayar['pembeli']} ({invoice_belum_bayar['hp']})\n"
                        f"Item: {item_str}\n"
                        f"Total Tagihan: Rp{invoice_belum_bayar['total']:,}\n"
                        f"---\n"
                        f"🤖 Analisis Struk AI:\n{hasil_ocr}"
                    )
                    tombol_verifikasi = {
                        "inline_keyboard": [
                            [
                                {"text": "✅ Konfirmasi Lunas", "callback_data": f"lunas:{no_inv}"},
                                {"text": "❌ Tolak Bukti", "callback_data": f"tolak:{no_inv}"},
                            ]
                        ]
                    }
                    await kirim_foto_telegram(ADMIN_CHAT_ID, incoming_photo_id, caption_admin, tombol_verifikasi)
                    invoice_belum_bayar["status"] = "Menunggu Verifikasi Admin"
                    simpan_satu_pesanan(invoice_belum_bayar)

                    user_text = (
                        f"{user_text}\n[SISTEM: Pelanggan mengirimkan foto bukti transfer untuk {no_inv} dan sudah diteruskan "
                        "ke Admin beserta hasil pemindaian struk. Sampaikan bahwa bukti pembayaran sedang diverifikasi Admin.]"
                    )
                elif invoice_sudah_bayar:
                    no_inv = invoice_sudah_bayar["invoice"]
                    caption_komplain = (
                        f"⚠️ FOTO KOMPLAIN / KLAIM RETUR! [CHAT_ID:{chat_id}]\n"
                        f"No. Invoice: {no_inv} ({invoice_sudah_bayar['status']})\n"
                        f"Pembeli: {invoice_sudah_bayar['pembeli']} ({invoice_sudah_bayar['hp']})\n"
                        f"Pesan Pelanggan: {user_text or '-'}\n\n"
                        "*(Reply/balas foto ini untuk chat langsung dengan pembeli)*"
                    )
                    await kirim_foto_telegram(ADMIN_CHAT_ID, incoming_photo_id, caption_komplain)
                    user_text = (
                        f"{user_text}\n[SISTEM: Pelanggan mengirimkan foto terkait pesanan yang sudah dibayar/dikirim ({no_inv}) "
                        "dan telah diteruskan sebagai laporan ke Admin toko. Sampaikan permintaan maaf atas kendalanya dan infokan Admin akan segera meninjau.]"
                    )
                else:
                    caption_umum = (
                        f"📩 FOTO MASUK DARI PELANGGAN ({nama_user}) [CHAT_ID:{chat_id}]\n"
                        f"Keterangan: {user_text or '-'}\n"
                        "*(Reply foto ini jika ingin membalas langsung ke pelanggan)*"
                    )
                    await kirim_foto_telegram(ADMIN_CHAT_ID, incoming_photo_id, caption_umum)
                    user_text = (
                        f"{user_text}\n[SISTEM: Pelanggan mengirimkan foto dan sudah diteruskan ke Admin toko.]"
                    )

    if user_text == "/start":
        if is_admin:
            await kirim_pesan_telegram(
                chat_id,
                f"Halo Bos {nama_user}! Mode ADMIN TOKO aktif.\n\n"
                "Perintah & Fitur Admin:\n"
                "1. Tambah Produk + Modal HPP + Foto (kirim foto + caption):\n"
                "   'Simpan produk Kemeja Linen harga 125000 modal 70000 stok 15 berat 350 gram deskripsi Bahan linen adem'\n"
                "2. Setting Ongkir JNE & J&T:\n"
                "   'Atur ongkir: Pengiriman dari Surabaya. J&T EZ & JNE Reguler per kg: Surabaya 10000, Jatim 12000, Jateng 16000, Jabodetabek 19000, Luar Jawa 35000.'\n"
                "3. Buat Kode Promo/Voucher:\n"
                "   'Buat promo HEMAT15 potongan 15000 minimal belanja 100000'\n"
                "4. Input Resi Pengiriman:\n"
                "   'Update resi INV-20261202-001 resi JP1234567890'\n"
                "5. Laporan & Data: /katalog | /pesanan | /laporan",
            )
        else:
            kb_katalog = buat_keyboard_katalog()
            await kirim_pesan_telegram(
                chat_id,
                f"Halo {nama_user}! Selamat datang di layanan Customer Service kami.\n"
                "Silakan pilih produk di bawah ini untuk melihat foto & detailnya, atau langsung ketik kebutuhan Kakak:",
                reply_markup=kb_katalog,
            )
        return {"ok": True}

    if user_text == "/reset":
        if redis:
            redis.delete(f"chat_history:{chat_id}")
        await kirim_pesan_telegram(chat_id, "Sesi obrolan telah di-reset.")
        return {"ok": True}

    if user_text == "/katalog":
        kb_katalog = buat_keyboard_katalog()
        await kirim_pesan_telegram(
            chat_id,
            f"DAFTAR KATALOG & STOK:\n\n{cek_katalog_dan_stok()}\n\nKlik tombol produk di bawah untuk melihat foto & detail:",
            reply_markup=kb_katalog,
        )
        return {"ok": True}

    if user_text == "/pesanan" and is_admin:
        await kirim_pesan_telegram(chat_id, f"REKAP PESANAN MASUK:\n\n{cek_rekap_pesanan(15)}")
        return {"ok": True}

    if user_text == "/laporan" and is_admin:
        await kirim_pesan_telegram(chat_id, buat_laporan_laba_bersih())
        return {"ok": True}

    await kirim_status_mengetik(chat_id)

    sop_toko = ambil_sop_toko()
    aturan_ongkir = ambil_aturan_ongkir()
    katalog_sekarang = ambil_katalog()
    daftar_foto_tersedia = {
        nama: info["photo_id"] for nama, info in katalog_sekarang.items() if info.get("photo_id")
    }

    notifikasi_resi_pelanggan = []
    antrean_notif_admin = []
    antrean_eskalasi_admin = []

    def catat_invoice_pelanggan(
        nama_pembeli: str,
        no_hp: str,
        alamat_lengkap: str,
        items_json: str,
        ongkir: int,
        kurir: str = "J&T EZ",
        kode_promo: str = "",
        catatan: str = "-",
    ) -> str:
        """Membuat tagihan INVOICE resmi untuk satu atau banyak item produk sekaligus setelah pelanggan sepakat memesan."""
        return buat_pesanan_multi_item_dan_invoice(
            nama_pembeli=nama_pembeli,
            no_hp=no_hp,
            alamat_lengkap=alamat_lengkap,
            items_json=items_json,
            ongkir=ongkir,
            kurir=kurir,
            kode_promo=kode_promo,
            catatan=catatan,
            customer_chat_id=chat_id,
            antrean_notif_admin=antrean_notif_admin,
        )

    def lacak_pesanan_saya(no_invoice: str = "") -> str:
        """Mengecek status pembayaran, nomor resi, dan pelacakan pengiriman paket milik pelanggan."""
        return cek_status_dan_tracking_pesanan(no_invoice=no_invoice, customer_chat_id=chat_id)

    def batalkan_pesanan_saya(no_invoice: str = "") -> str:
        """Membatalkan pesanan milik pelanggan yang masih berstatus Menunggu Pembayaran."""
        return batalkan_pesanan_belum_bayar(no_invoice=no_invoice, customer_chat_id=chat_id)

    def hubungi_admin_manusia(ringkasan_pesan: str) -> str:
        """Meneruskan pertanyaan khusus, komplain, atau permintaan bicara dengan Admin/pemilik toko secara langsung."""
        antrean_eskalasi_admin.append((chat_id, nama_user, ringkasan_pesan))
        return "Pesan Anda telah diteruskan langsung ke Admin toko. Mohon ditunggu sebentar, Admin akan membalas di ruang chat ini."

    def kirim_update_resi_ke_pelanggan(no_invoice: str, no_resi: str, kurir: str = "") -> str:
        """[KHUSUS ADMIN] Memperbarui nomor resi pengiriman pada suatu invoice dan otomatis mengirimkan pemberitahuan resi ke pelanggan."""
        hasil = update_resi_pengiriman(no_invoice=no_invoice, no_resi=no_resi, kurir=kurir)
        if hasil.startswith("SUKSES_UPDATE_RESI|"):
            bagian = hasil.split("|")
            if bagian[1] and bagian[1] != "0":
                notifikasi_resi_pelanggan.append((bagian[1], bagian[2], bagian[3], bagian[4], bagian[5], bagian[6]))
            return f"Resi {bagian[6]} ({bagian[5]}) untuk {bagian[2]} berhasil disimpan dan notifikasi pengiriman otomatis dikirim ke pelanggan ({bagian[3]})!"
        return hasil

    if is_admin:
        system_prompt = (
            f"Kamu adalah Asisten Manajer Toko Online pribadi milik {nama_user}. "
            "Bantu pemilik toko mengelola katalog produk (harga, modal_hpp, stok, berat_gram, deskripsi, foto), "
            "menghapus produk, membuat kode voucher promo (`atur_kode_promo`), mengatur tarif per kg JNE Reguler & J&T EZ, "
            "mengatur SOP/rekening pembayaran, mengecek rekap pesanan, menghitung laporan laba bersih (`buat_laporan_laba_bersih`), "
            "dan memperbarui nomor resi pengiriman menggunakan `kirim_update_resi_ke_pelanggan`.\n"
            f"[SOP & INFO TOKO]\n{sop_toko}\n\n"
            f"[ATURAN ONGKIR SAAT INI]\n{aturan_ongkir}"
        )
        tools_gemini = [
            cek_katalog_dan_stok,
            atur_produk_dan_stok,
            hapus_produk_katalog,
            atur_kode_promo,
            atur_tarif_ongkir,
            simpan_sop_dan_rekening,
            cek_rekap_pesanan,
            buat_laporan_laba_bersih,
            kirim_update_resi_ke_pelanggan,
            hitung_ongkir_multi_item,
            catat_invoice_pelanggan,
            lacak_pesanan_saya,
            cari_di_internet,
        ]
    else:
        system_prompt = (
            f"Kamu adalah Customer Service (CS) resmi toko online yang ramah, sopan, dan cekatan melayani {nama_user}.\n"
            "ATURAN WAJIB CS (PATUHI KETAT):\n"
            "1. JIKA PELANGGAN HANYA BERTANYA PRODUK/HARGA/STOK: Panggil HANYA `cek_katalog_dan_stok`. JANGAN PERNAH memanggil `catat_invoice_pelanggan` sebelum pelanggan sepakat memesan dan memberikan data lengkap.\n"
            "2. Jika produk yang ditanyakan memiliki foto di daftar foto tersedia, sisipkan tag persis di bagian paling akhir balasanmu: [KIRIM_FOTO:Nama Produk Persis]\n"
            "3. Pelanggan boleh memesan BANYAK JENIS PRODUK sekaligus dalam satu keranjang. Gunakan `hitung_ongkir_multi_item` dengan format JSON list untuk menghitung total berat gabungan dan ongkir JNE Reguler / J&T EZ.\n"
            "4. Jika pelanggan menyebutkan kode promo/voucher, validasi terlebih dahulu dengan `cek_kode_promo`.\n"
            "5. JIKA PELANGGAN SUDAH SETUJU MEMESAN: Pastikan sudah ada 5 data wajib berikut sebelum memanggil `catat_invoice_pelanggan`: (1) Nama Penerima, (2) No HP/WA, (3) Alamat Lengkap + Kota/Kecamatan, (4) Daftar Produk & Jumlah masing-masing, dan (5) Pilihan Kurir (JNE Reguler / J&T EZ).\n"
            "6. JIKA PELANGGAN MENANYAKAN STATUS PESANAN / RESI / TRACKING: Panggil `lacak_pesanan_saya`. Jika ingin membatalkan pesanan yang belum dibayar, panggil `batalkan_pesanan_saya`.\n"
            "7. JIKA PELANGGAN MEMINTA BICARA DENGAN ADMIN MANUSIA, MENGAJUKAN KOMPLAIN/RETUR, ATAU NEGOSIASI GROSIR: Panggil `hubungi_admin_manusia`.\n\n"
            f"[DAFTAR PRODUK YANG MEMILIKI FOTO]\n{json.dumps(list(daftar_foto_tersedia.keys()))}\n\n"
            f"[ATURAN ONGKIR TOKO (JNE & J&T)]\n{aturan_ongkir}\n\n"
            f"[SOP & REKENING PEMBAYARAN]\n{sop_toko}"
        )
        tools_gemini = [
            cek_katalog_dan_stok,
            cek_kode_promo,
            hitung_ongkir_multi_item,
            catat_invoice_pelanggan,
            lacak_pesanan_saya,
            batalkan_pesanan_saya,
            hubungi_admin_manusia,
            cari_di_internet,
        ]

    riwayat_lama = ambil_riwayat_chat(chat_id)
    balasan = None

    if gemini_client:
        daftar_model = ["gemini-3.8-flash", "gemini-3.1-pro-preview"]
        try:
            for m in gemini_client.models.list():
                nama = m.name.replace("models/", "")
                if (
                    "gemini" in nama
                    and nama not in daftar_model
                    and not any(x in nama for x in ["1.0", "1.5", "2.0", "2.5", "embedding", "imagen", "veo", "aqa", "tts", "audio"])
                ):
                    daftar_model.append(nama)
        except Exception:
            pass

        contents = [
            types.Content(role=p["role"], parts=[types.Part.from_text(text=p["text"])])
            for p in riwayat_lama
        ]
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=tools_gemini,
            temperature=0.4,
        )

        for nama_model in daftar_model[:4]:
            try:
                response = gemini_client.models.generate_content(
                    model=nama_model, contents=contents, config=config
                )
                balasan = response.text
                if balasan:
                    break
            except Exception:
                continue

    if not balasan and groq_client:
        try:
            balasan = tanya_groq(
                system_prompt,
                riwayat_lama,
                user_text,
                is_admin,
                chat_id,
                nama_user,
                notifikasi_resi_pelanggan,
                antrean_notif_admin,
                antrean_eskalasi_admin,
            )
        except Exception:
            pass

    if balasan:
        foto_dikirim = None
        if "[KIRIM_FOTO:" in balasan:
            bagian_awal, sisa = balasan.split("[KIRIM_FOTO:", 1)
            nama_produk_foto, bagian_akhir = sisa.split("]", 1)
            nama_produk_foto = nama_produk_foto.strip()
            balasan = (bagian_awal + bagian_akhir).strip()

            for nama_katalog, pid in daftar_foto_tersedia.items():
                if nama_produk_foto.lower() in nama_katalog.lower():
                    foto_dikirim = (pid, nama_katalog)
                    break

        riwayat_lama.append({"role": "user", "text": user_text})
        riwayat_lama.append({"role": "model", "text": balasan})
        simpan_riwayat_chat(chat_id, riwayat_lama)

        if foto_dikirim:
            info_p = katalog_sekarang[foto_dikirim[1]]
            caption_foto = (
                f"{foto_dikirim[1]} — Rp{info_p['harga']:,}\n"
                f"Berat: {info_p.get('berat_gram', 300)} gr | Stok: {info_p['stok']} pcs"
            )
            await kirim_foto_telegram(chat_id, foto_dikirim[0], caption_foto)

        await kirim_pesan_telegram(chat_id, balasan)

        for cust_id, inv, nama_p, item_p, kurir_p, resi_p in notifikasi_resi_pelanggan:
            tombol_terima = {
                "inline_keyboard": [
                    [{"text": "📦 Pesanan Sudah Diterima", "callback_data": f"terima:{inv}"}]
                ]
            }
            teks_resi = (
                f"📦 PAKET TELAH DIKIRIM!\n\n"
                f"Halo Kak {nama_p}, pesanan Anda dengan nomor invoice {inv} ({item_p}) telah diserahkan ke kurir.\n"
                f"• Ekspedisi: {kurir_p}\n"
                f"• Nomor Resi: {resi_p}\n\n"
                f"Kakak bisa membalas 'Lacak paket {inv}' kapan saja untuk mengecek status pengiriman, "
                "atau tekan tombol di bawah ini jika paket sudah sampai dengan baik:"
            )
            await kirim_pesan_telegram(cust_id, teks_resi, reply_markup=tombol_terima)

        if not is_admin and ADMIN_CHAT_ID:
            for order_baru in antrean_notif_admin:
                item_str = order_baru.get("ringkasan_produk") or f"{order_baru.get('produk')} x {order_baru.get('jumlah')} pcs"
                info_diskon = f"Diskon ({order_baru['kode_promo']}): -Rp{order_baru['diskon']:,}\n" if order_baru.get("diskon", 0) > 0 else ""
                notif_admin = (
                    f"🔔 INVOICE BARU DIBUAT! [CHAT_ID:{chat_id}]\n"
                    f"Invoice: {order_baru['invoice']}\n"
                    f"Pembeli: {order_baru['pembeli']} ({order_baru['hp']})\n"
                    f"Alamat: {order_baru['alamat']}\n"
                    f"Item: {item_str}\n"
                    f"Berat Total: {order_baru['berat_total']}\n"
                    f"{info_diskon}"
                    f"Kurir & Ongkir: {order_baru['kurir']} (Rp{order_baru['ongkir']:,})\n"
                    f"TOTAL TAGIHAN: Rp{order_baru['total']:,}\n"
                    f"*(Stok belum dipotong hingga Anda klik Konfirmasi Lunas)*"
                )
                await kirim_pesan_telegram(ADMIN_CHAT_ID, notif_admin)

            for cust_id, cust_name, ringkasan in antrean_eskalasi_admin:
                notif_eskalasi = (
                    f"🙋‍♂️ PERMINTAAN BANTUAN ADMIN! [CHAT_ID:{cust_id}]\n"
                    f"Dari Pelanggan: {cust_name}\n"
                    f"Pesan/Kendala: {ringkasan}\n\n"
                    "*(Geser/Reply pesan ini di Telegram untuk membalas langsung ke chat pelanggan)*"
                )
                await kirim_pesan_telegram(ADMIN_CHAT_ID, notif_eskalasi)
    else:
        await kirim_pesan_telegram(chat_id, "Mohon maaf Kak, sistem CS kami sedang sibuk. Silakan kirim ulang pesan sebentar lagi.")

    return {"ok": True}
