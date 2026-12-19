# OxideRevival 5X — деплой на Railway (бесплатно)

Bu papka — o'yin serverining **Docker** ko'rinishi. Railway'ga yuklasangiz, server bulutda
ishlaydi va **do'stingiz uzoqdan** o'sha serverga kiradi. Ikkalangiz **bitta dunyoda** bo'lasiz
(bitta jarayon, bitta `world_save.json`, 20 kishi sig'adi).

Ichida: `survival_1x` rejimi (OxideRevival 5X, 5x reyt), TCP **7778** portda, `0.0.0.0` ga bog'lanadi.

---

## 0. Nima kerak

| Narsa | Izoh |
|---|---|
| Railway akкаунт | railway.com — karta kerak emas, 30 kunlik Trial ($5) → keyin Free ($5/oy kredit) |
| GitHub akкаунт | Trial to'liq ($5, tashqi tarmoq ochiq) bo'lishi uchun GitHub bilan verify qilinadi. Verify qilinmasa "limited trial": tashqi tarmoq cheklangan → PlayFab statistikasi ishlamaydi |
| PlayFab secret key | `139632` titlning secret key (lokal faylda bor) — uni **GitHub'ga qo'ymang**, Railway **Variables** ga yozing |

---

## 1. Yuklash (2 yo'l)

**A) GitHub orqali (tavsiya, keyin avtomatik deploy)**

```bash
cd railway_bundle
git init && git add . && git commit -m "OxideRevival 5X railway"
git branch -M main
git remote add origin https://github.com/<siz>/oxiderevival-railway.git
git push -u origin main
```
`.gitignore` ichida `playfab_secret.txt` bor — secret repo'ga tushmaydi.

**B) Railway CLI orqali (GitHub'siz)**

```bash
npm i -g @railway/cli
railway login
cd railway_bundle
railway init            # yangi project
railway up              # papkani yuklaydi va Dockerfile bilan build qiladi
```

---

## 2. Variables (Railway → service → Variables)

| Kalit | Qiymat |
|---|---|
| `PLAYFAB_SECRET_KEY` | `<139632 secret key>` — **majburiy**, aks holda PlayFab statistikasi yo'q |
| `REVOKED_PAID_ACCESS` | `0` (default, Telegram proходka o'chirilgan) |
| `HEALTH_PORT` | `8080` (default) |

Boshqa hech narsa kerak emas. Ichki port **7778** (o'zgartirmang — TCP proxy shu portga ulanadi).

---

## 3. Volume (JUDA MUHIM)

Railway → service → **Settings → Volumes → Add Volume**, mount path:

```
/app/01_SURVIVAL_1X_7778
```

Nima uchun: butun o'yin holati (dunyo, qurilgan uylar, yashiklar, o'yinchilar, `wipe.json`) shu
papkada. Volume bo'lmasa — har redeploy'da dunyo noldan boshlanadi.
Birinchi ishga tushishda papka bo'sh bo'ladi, entrypoint kodni image'dan o'zi ko'chiradi.

Keyingi deploy'larda: kod image'dan yangilanadi, **holat fayllari saqlanadi**
(`players.json`, `world_save.json`, `bans.json`, `server_rates.json` va h.k.).

---

## 4. TCP Proxy (o'yin porti)

Railway → service → **Settings → Networking → TCP Proxy** → internal port:

```
7778
```

Railway sizga shunday manzil beradi: `shuttle.proxy.rlwy.net:15140` (domен va port har xil bo'ladi).
**Port 7778 emas** — proxy o'z portini beradi. Shu sababli 5-qadam kerak.

Ixtiyoriy: HTTP domen (`Generate Domain`) qo'shsangiz, brauzerda status ko'rasiz:
`https://<domen>/` → JSON (`game_port_listening: true`), `/health` → `ok`.

---

## 5. PlayFab Title Data (klient shu yerdan manzil oladi)

PlayFab → Game Manager → **139632** → Title Data (yoki `Admin/SetTitleData`):

| Kalit | Qiymat | Misol |
|---|---|---|
| `revived_server_ip` | Railway TCP proxy **domенi** | `shuttle.proxy.rlwy.net` |
| `revived_server_port` | Railway TCP proxy **porti** | `15140` |

CloudScript `GetServersList` rev **4** shu ikkala kalitni o'qiydi. Kalitlar bo'sh bo'lsa — hammasi
avvalgidek `127.0.0.1:7778` (ya'ni telefoningizdagi lokal server).

**Agar klient domendni qabul qilmasa** (faqat IP kutayotgan bo'lsa):

```bash
getent hosts shuttle.proxy.rlwy.net     # yoki: nslookup shuttle.proxy.rlwy.net
# -> 1.2.3.4
```
`revived_server_ip = 1.2.3.4` qilib qo'ying (port o'zgarmaydi). Railway proxy SNI talab qilmaydi,
shuning uchun IP odatda ishlaydi. IP o'zgarib qolsa — qayta resolve qilib yangilang.

---

## 6. Tekshirish

1. Railway → **Deployments → Logs** ichida:
   ```
   == OxideRevival 5X / Railway ==
   volume пуст -> разворачиваю сервер из образа
   SERVER: OxideRevival 5X PORT: 7778 VERSION: 369744028
   PLAYFAB: игроков 0 отправлено (code=200, ...)
   ```
2. Brauzerda HTTP domen (agar qo'shgan bo'lsangiz): `game_port_listening: true`.
3. O'yinda: server ro'yxatida **OxideRevival 5X** ko'rinadi. Do'stingiz ham **139632 patch qilingan APK**
   bilan kirsa — bir dunyoda o'ynaysiz.

---

## 7. Free/Trial limitlari va taxminiy xarajat

| | Trial (30 kun) | Free (doimiy, $0) |
|---|---|---|
| Kredit | $5 bir marta | $5 / oy |
| RAM (servis) | 1 GB | **0.5 GB** |
| CPU | 2 vCPU | 1 vCPU |
| Volume | 0.5 GB | 0.5 GB |
| Uyqu | yo'q | 5–10 daqiqa **chiquvchi** trafik bo'lmasa uxlaydi |

O'lchov (bo'sh server): **RAM ≈ 110 MB**, **CPU ≈ 4%**, chiqish trafigi deyarli 0.
Har 30 sekundda PlayFab'ga heartbeat ketadi → servis **uxlab qolmaydi** (lekin kredit ham yonadi).

Taxmin: RAM ~$1.1 + CPU ~$0.8 + trafik (2 o'yinchi) ~$1–2 → **oyiga ~$3–4**, ya'ni $5 kreditga sig'adi.
0.5 GB RAM 2–4 o'yinchiga yetadi; 6+ o'yinchi bo'lsa Trial/Hobby kerak bo'ladi.

> Railway'da real limit — **RAM** va **chiquvchi trafik**. Doimiy 24/7 o'yin uchun bepul variantlar
> ichida eng barqarori: Oracle Cloud Always Free (ARM VM) yoki telefoningiz + Tailscale.

---

## 8. Yangilash / o'chirish

```bash
git add -A && git commit -m "update" && git push     # Railway o'zi redeploy qiladi
railway down                                          # servisni to'xtatish
```
Dunyo holati volume'da qoladi. Dunyoni noldan boshlash (wipe) uchun Railway'da volume'ni o'chirib
qayta yarating (yoki ichidagi `world_save.json`/`players.json` ni o'chiring).

---

## 9. Muammolar

| Belgisi | Sabab / yechim |
|---|---|
| Logda `Address already in use` | bitta servis ikki marta ishga tushgan; deploysni bittaga tushiring |
| `PLAYFAB_SECRET_KEY не задан` | Variables'ga kalit qo'shilmagan |
| Klient serverни ko'rmaydi | `revived_server_ip` / `revived_server_port` hali qo'yilmagan yoki proxy porti noto'g'ri |
| Ulanadi, keyin uziladi | Free planda uxlab qolgan (heartbeat ishlamayapti — secret key tekshiring) yoki 0.5 GB RAM yetmagan |
| Dunyo har deploy'da nolga tushadi | Volume mount path noto'g'ri: `/app/01_SURVIVAL_1X_7778` bo'lishi kerak |
