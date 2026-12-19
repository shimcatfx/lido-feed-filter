"""Фільтр XML-фіду lido.ua для імпорту в Prom.
Завантажує фід, прибирає товари з виключених категорій і артикулів
та теги <old_price> (Prom робить з них знижки),
товарам в наявності (available="true") додає in_stock="true" - на Prom це «Готово до відправки»,
тимчасово знімає з наявності артикули з temp_unavailable (до вказаної дати включно, за Києвом),
товари, що продаються упаковкою (minimum_order_quantity > 1), переводить на ціну за 1 шт
(lido множить ціну на розмір упаковки, а залишок ділить на нього: 114 грн / 3,33 блоку замість 19 грн / 20 шт),
якщо задано LIDO_API_KEY - бере актуальні залишки з API lido (catalog/list-all) і за ними
ставить наявність (XML lido оновлюється раз на добу, API - в реальному часі; ціни лишаються з XML, там РРЦ),
зберігає результат у out/feed.xml і out/stock.json (id -> 1/0, для скрипта щогодинних правок на Prom). Якщо щось пішло не так - завершується з помилкою
і старий файл не перезаписується."""
import json, os, re, sys, urllib.request, xml.etree.ElementTree as ET, datetime

cfg = json.load(open('config.json', encoding='utf-8'))
url = os.environ.get('LIDO_URL') or (sys.argv[1] if len(sys.argv) > 1 else '')
if not url:
    sys.exit('LIDO_URL не задано')

if url.startswith('http'):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    data = urllib.request.urlopen(req, timeout=300).read().decode('utf-8')
else:
    data = open(url, encoding='utf-8').read()

# актуальні залишки з API lido: {id: кількість}. Якщо API не відповів - працюємо як раніше, лише з XML
api, api_err = {}, ''
api_key = os.environ.get('LIDO_API_KEY', '').strip()
if api_key and cfg.get('api_stock', True):
    for attempt in range(2):
        try:
            req = urllib.request.Request('https://opt.lido.ua/api/catalog/list-all?access-token=' + api_key,
                                         headers={'User-Agent': 'Mozilla/5.0'})
            js = json.loads(urllib.request.urlopen(req, timeout=180).read().decode('utf-8'))
            lst = js['data']['list'] if js.get('success') else []
            api = {str(it['id']): float(it.get('amount') or 0) for it in lst}
            if len(api) < cfg['min_offers']:
                api_err, api = f'API повернув лише {len(api)} товарів - не використовую', {}
            else:
                api_err = ''
                break
        except Exception as e:
            api_err = f'API недоступний: {type(e).__name__}'
elif not api_key:
    api_err = 'LIDO_API_KEY не задано'

if '<yml_catalog' not in data or '</yml_catalog>' not in data:
    sys.exit('Файл неповний або не YML')

# назви категорій -> id (щоб працювало, навіть якщо lido змінить id)
cats = dict(re.findall(r'<category id="(\d+)"[^>]*>([^<]*)</category>', data))
excl_cat = set(cfg['exclude_category_ids'])
names = set(n.strip().lower() for n in cfg['exclude_category_names'])
excl_cat |= {cid for cid, n in cats.items() if n.strip().lower() in names}
excl_sku = set(s.strip() for s in cfg['exclude_skus'])

# тимчасово «немає в наявності»: {"артикул": "РРРР-ММ-ДД"} - до цієї дати включно (Київ),
# після неї правило саме перестає діяти, товар повертається з наявністю від lido
try:
    from zoneinfo import ZoneInfo
    today = datetime.datetime.now(ZoneInfo('Europe/Kyiv')).date().isoformat()
except Exception:
    today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2)).date().isoformat()
temp_off = {k.strip(): v for k, v in cfg.get('temp_unavailable', {}).items() if today <= v}

ready = cfg.get('ready_to_ship', True)
per_piece = cfg.get('per_piece_packs', False)
kept = removed = ready_cnt = off_cnt = piece_cnt = api_off = api_on = 0
stock = {}  # id -> 1/0 після всіх правил (для out/stock.json)
STOCK_CAP = cfg.get('api_stock_cap', 20)  # lido у XML показує не більше 20 шт

def to_per_piece(block):
    """minimum_order_quantity = N > 1: ціна / N (ціна за 1 шт, як у кабінеті lido), залишок * N (у штуках).
    Тег minimum_order_quantity прибирається: lido продає ці товари поштучно."""
    global piece_cnt
    mo = re.search(r'<minimum_order_quantity>\s*([\d.,]+)\s*</minimum_order_quantity>', block)
    if not mo:
        return block
    n = float(mo.group(1).replace(',', '.'))
    if n <= 1:
        return block
    pm = re.search(r'<price>\s*([\d.,]+)\s*</price>', block)
    if not pm:
        return block
    price = float(pm.group(1).replace(',', '.')) / n
    block = block[:pm.start()] + f'<price>{price:.2f}</price>' + block[pm.end():]
    block = re.sub(r'<stock_quantity>\s*([\d.,]+)\s*</stock_quantity>',
                   lambda m: f'<stock_quantity>{round(float(m.group(1).replace(",", ".")) * n)}</stock_quantity>',
                   block)
    # lido продає поштучно, мін. замовлення на Prom не потрібне - прибираємо тег
    block = re.sub(r'\s*<minimum_order_quantity>[^<]*</minimum_order_quantity>', '', block)
    piece_cnt += 1
    return block

def mark_off(block):
    """available="false" без in_stock, і так само дочірні теги <available>false</available>
    та <stock_quantity>0</stock_quantity>: lido дублює наявність тегом, а Prom бере ОСТАННЄ значення."""
    head = re.match(r'<offer\b[^>]*>', block).group(0)
    new = re.sub(r'\s+in_stock="[^"]*"', '', head)
    if re.search(r'\bavailable="', new):
        new = re.sub(r'\bavailable="[^"]*"', 'available="false"', new)
    else:
        new = new[:-1].rstrip() + ' available="false">'
    body = block[len(head):]
    body = re.sub(r'<available>[^<]*</available>', '<available>false</available>', body)
    body = re.sub(r'<stock_quantity>[^<]*</stock_quantity>', '<stock_quantity>0</stock_quantity>', body)
    return new + body

def is_on(block):
    head = re.match(r'<offer\b[^>]*>', block).group(0)
    return bool(re.search(r'\bavailable="true"', head))

def mark_on(block, qty):
    """Товар є за API, а в XML (вчорашньому) - немає: available="true", <available>true</available>,
    stock_quantity = залишок з API (не більше STOCK_CAP), якщо в XML був 0."""
    head = re.match(r'<offer\b[^>]*>', block).group(0)
    if re.search(r'\bavailable="', head):
        new = re.sub(r'\bavailable="[^"]*"', 'available="true"', head)
    else:
        new = head[:-1].rstrip() + ' available="true">'
    body = block[len(head):]
    body = re.sub(r'<available>[^<]*</available>', '<available>true</available>', body)
    q = max(1, min(int(qty), STOCK_CAP))
    body = re.sub(r'<stock_quantity>\s*0*(\.0*)?\s*</stock_quantity>', f'<stock_quantity>{q}</stock_quantity>', body)
    return new + body

def apply_api(block, oid):
    """Наявність за API lido: 0 -> немає, >0 -> є. Товари, яких немає в API, не чіпаємо."""
    global api_off, api_on
    if oid not in api:
        return block
    on_api, on_xml = api[oid] > 0, is_on(block)
    if on_xml and not on_api:
        api_off += 1
        return mark_off(block)
    if on_api and not on_xml:
        api_on += 1
        return mark_on(block, api[oid])
    return block

def mark_ready(block):
    """available="true" -> додаємо in_stock="true" (Prom: «Готово до відправки»)."""
    global ready_cnt
    head = re.match(r'<offer\b[^>]*>', block).group(0)
    if not re.search(r'\bavailable="true"', head):
        return block
    ready_cnt += 1
    if re.search(r'\bin_stock="', head):
        new = re.sub(r'\bin_stock="[^"]*"', 'in_stock="true"', head)
    else:
        new = head[:-1].rstrip() + ' in_stock="true">'
    return new + block[len(head):]

def offer_sub(m):
    global kept, removed
    block = m.group(0)
    cid = re.search(r'<categoryId>(\d+)</categoryId>', block)
    sku = re.search(r'<vendorCode>(.*?)</vendorCode>', block, re.S)
    if (cid and cid.group(1) in excl_cat) or (sku and sku.group(1).strip() in excl_sku):
        removed += 1
        return ''
    global off_cnt
    kept += 1
    oid = re.match(r'<offer\b[^>]*\bid="([^"]+)"', block)
    oid = oid.group(1) if oid else ''
    if per_piece:
        block = to_per_piece(block)
    if api:
        block = apply_api(block, oid)
    if sku and sku.group(1).strip() in temp_off:
        off_cnt += 1
        block = mark_off(block)
    elif ready:
        block = mark_ready(block)
    if oid:
        stock[oid] = 1 if is_on(block) else 0
    return block

out = re.sub(r'<offer\b.*?</offer>\s*', offer_sub, data, flags=re.S)
out = re.sub(r'\s*<category id="(\d+)"[^>]*>[^<]*</category>',
             lambda m: '' if m.group(1) in excl_cat else m.group(0), out)

# <old_price> Prom перетворює на знижку і віднімає її від ціни - прибираємо
old_removed = 0
if cfg.get('strip_old_price', True):
    out, old_removed = re.subn(r'\s*<old_price>[^<]*</old_price>', '', out)

ET.fromstring(out.encode('utf-8'))  # перевірка, що XML коректний
if kept < cfg['min_offers']:
    sys.exit(f'Підозріло мало товарів: {kept} (мінімум {cfg["min_offers"]})')

os.makedirs('out', exist_ok=True)
open('out/feed.xml', 'w', encoding='utf-8').write(out)
json.dump({'updated': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
           'api': bool(api), 'stock': stock}, open('out/stock.json', 'w', encoding='utf-8'), separators=(',', ':'))
now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
open('out/status.md', 'w', encoding='utf-8').write(
    f'# Статус фіду\n\nОновлено: {now}\n\nТоварів у фіді: {kept}\n\nВиключено: {removed}\n\n'
    f'Виключені категорії (id): {", ".join(sorted(excl_cat))}\n\n'
    f'Прибрано тегів old_price: {old_removed}\n\n'
    f'«Готово до відправки» (in_stock="true"): {ready_cnt}\n\n'
    f'Ціна за 1 шт замість упаковки (minimum_order_quantity > 1): {piece_cnt}\n\n'
    f'Наявність з API lido: {"так" if api else "ні - " + api_err}; знято з наявності {api_off}, повернуто {api_on}\n\n'
    f'Тимчасово немає в наявності: {off_cnt} '
    f'({", ".join(f"{k} до {v}" for k, v in sorted(temp_off.items())) or "-"})\n')
print(f'OK: залишено {kept}, виключено {removed}, old_price прибрано {old_removed}, готово до відправки {ready_cnt}, тимчасово немає {off_cnt}, ціна за 1 шт {piece_cnt}, API: {"так" if api else api_err} (знято {api_off}, повернуто {api_on}), категорії {sorted(excl_cat)}')
