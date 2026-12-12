from codecs import encode, decode
import os
import re
import sqlite3
import time
import requests
from lxml import etree

BASE_URL = 'https://www.wnacg.com'
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wnacg-box.db')
SAVE_ROOT = 'F:/wnacg'

PROXIES = {
    'http': 'http://127.0.0.1:7890',
    'https': 'http://127.0.0.1:7890',
}

HEADER = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0'
    )
}

CATEGORIES = {
    '1': ('同人志（汉化）', f'{BASE_URL}/albums-index-cate-1.html'),
    '2': ('CG漫画', f'{BASE_URL}/albums-index-cate-22.html'),
    '3': ('cosplay', f'{BASE_URL}/albums-index-cate-3.html'),
    '4': ('单行本（汉化）', f'{BASE_URL}/albums-index-cate-9.html'),
    '5': ('AI画集', f'{BASE_URL}/albums-index-cate-37.html'),
}


def make_session(proxies=None):
    session = requests.Session()
    session.headers.update(HEADER)
    if proxies is not None:
        session.trust_env = False
        session.proxies.update(proxies)
    return session


SESSION = make_session(PROXIES)


# 创建各分类的url类
def url_select():
    n = input(
        "请选择类型：\n"
        "1.同人志（汉化）；\n"
        "2.3D漫画；\n"
        "3.cosplay；\n"
        "4.单行本（汉化）；\n"
        "5.AI画集；\n"
        "请输入:"
    ).strip()
    while n not in CATEGORIES:
        n = input('请重新输入:').strip()
    return CATEGORIES[n]


# 用于得到搜索内容的最大页面值
def page_max(url):
    resp = SESSION.get(url=url, timeout=20)
    resp.raise_for_status()
    tree = etree.HTML(resp.text)

    try:
        p = tree.xpath('//*[@id="bodywrap"]/div[2]/div[2]/div/a/text()')[-1]
    except IndexError:
        print('搜索无结果或页面结构异常，请检查网络与域名')
        exit()
    return p


# 将首页url进行对应页数url转换
def page_select(url, page):
    return url.replace('albums-index', f'albums-index-page-{page}', 1)


# 将搜索时候得到的名称中的不规范字符去掉
def em(n):
    n = n.replace('<em>', '').replace('</em>', '')
    for ch in ['/', ':', '*', '"', '<', '>', '|', '？', '\\', '\\xa0\\xa0', '?']:
        n = n.replace(ch, '')
    return n.strip()


# 图片文件的下载函数，并保存到wnacg/temp文件夹。
def pic_download(filepath, url, max_retries=5):
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('/'):
        url = BASE_URL + url

    os.makedirs(os.path.dirname(filepath), exist_ok=True)
    for attempt in range(1, max_retries + 1):
        try:
            resp = SESSION.get(url=url, timeout=20)
            resp.raise_for_status()
            with open(filepath, "wb") as f:
                f.write(resp.content)
            print(os.path.basename(filepath) + ' 下载完毕')
            return True
        except Exception as e:
            print(f"封面下载失败（第{attempt}/{max_retries}次）：{e}")
            time.sleep(1)
    return False


# 取得zip文件的下载链接（适配新版下载页）
def get_zip_link(b_link, max_retries=5):
    if not b_link.startswith('http'):
        b_link = BASE_URL + b_link

    for attempt in range(1, max_retries + 1):
        try:
            box_resp = SESSION.get(url=b_link, timeout=20)
            box_resp.raise_for_status()
            box_page_tree = etree.HTML(box_resp.text)

            zp = box_page_tree.xpath('//*[@id="ads"]/a/@href')
            if not zp:
                zp = box_page_tree.xpath('//a[contains(@href, "download-index-aid")]/@href')
            if not zp:
                raise ValueError('详情页未找到下载入口链接')

            zp_url = zp[0] if zp[0].startswith('http') else BASE_URL + zp[0]

            dl_resp = SESSION.get(url=zp_url, timeout=20)
            dl_resp.raise_for_status()
            dl_html = dl_resp.text
            download_page_tree = etree.HTML(dl_html)

            # 1) 优先提取新版下载页 Server 2 直链
            zip_lnk = download_page_tree.xpath('//*[@id="download-area"]//a[@class="ads"]/@href')
            # 2) 兼容旧版页面结构
            if not zip_lnk:
                zip_lnk = download_page_tree.xpath('//*[@id="adsbox"]/a[1]/@href')

            if zip_lnk:
                raw_link = zip_lnk[0]
                full_link = 'https:' + raw_link if raw_link.startswith('//') else raw_link
                print(full_link)
                return full_link

            # 3) 若只有 Server 1（JS Worker API），调用接口生成直链
            api_match = re.search(r'WORKER_API:\s*"([^"]+)"', dl_html)
            key_match = re.search(r'FILE_KEY:\s*"([^"]+)"', dl_html)
            name_match = re.search(r'FILE_NAME:\s*"([^"]+)"', dl_html)
            if api_match and key_match:
                api_resp = SESSION.post(
                    api_match.group(1),
                    json={
                        'file_key': key_match.group(1),
                        'file_name': name_match.group(1) if name_match else 'archive.zip',
                    },
                    timeout=20,
                )
                api_data = api_resp.json()
                if api_data.get('success') and api_data.get('url'):
                    print(api_data['url'])
                    return api_data['url']

            # 4) 检查是否为合集多章节页（无整本 zip）
            if download_page_tree.xpath('//*[@id="ch-wrap"]'):
                print(f'提示：{b_link} 为合集页面（仅支持分章节下载），已跳过')
                return None

            raise ValueError('下载页未找到有效的 ZIP 链接')
        except Exception as e:
            print(f"获取下载链接出错（第{attempt}/{max_retries}次）：{e}")
            time.sleep(1)
    return None


def download_zip(zip_lnk, nam, typ, max_retries=5):
    if not zip_lnk:
        return False

    target_dir = os.path.join(SAVE_ROOT, typ)
    os.makedirs(target_dir, exist_ok=True)
    filepath = os.path.join(target_dir, f'{em(nam)}.zip')
    if os.path.exists(filepath):
        print(f'请勿重复下载：{filepath}')
        return False

    for attempt in range(1, max_retries + 1):
        try:
            with SESSION.get(zip_lnk, stream=True, timeout=30) as response:
                response.raise_for_status()
                total_size = int(response.headers.get('content-length', 0))
                block_size = 1048576  # 1 MB
                progress = 0
                with open(filepath, 'wb') as f:
                    for data in response.iter_content(block_size):
                        if not data:
                            continue
                        progress += len(data)
                        f.write(data)
                        if total_size > 0:
                            done = int(50 * progress / total_size)
                            print("\r[%s%s] %.1f%%" % ('=' * done, ' ' * (50 - done), 100 * progress / total_size), end='')
                print()
            if total_size == 0 or progress == total_size:
                return True
            print('文件下载不完整，将重新下载')
        except Exception as e:
            print(f"\n下载出错（第{attempt}/{max_retries}次）：{e}")
            time.sleep(1)
    return False


# 以下是用来写入，读取及更新库的函数
def database_write_box(t_list, c_list, b_list, typ):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            f'CREATE TABLE IF NOT EXISTS "{typ}" '
            '(title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, cover_flag INTEGER, zip_flag INTEGER)'
        )
        print('正在写入图集列表数据库')
        for c in zip(t_list, c_list, b_list):
            cur.execute(f'INSERT OR IGNORE INTO "{typ}" (title, cover_link, box_link) VALUES (?, ?, ?)', c)
        conn.commit()


def database_update_box(t_list, c_list, b_list, typ):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            f'CREATE TABLE IF NOT EXISTS "{typ}" '
            '(title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, cover_flag INTEGER, zip_flag INTEGER)'
        )
        cur.execute('DROP TABLE IF EXISTS temp_table')
        cur.execute(f'ALTER TABLE "{typ}" RENAME TO temp_table')
        cur.execute(
            f'CREATE TABLE IF NOT EXISTS "{typ}" '
            '(title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, cover_flag INTEGER, zip_flag INTEGER)'
        )
        print('正在写入图集列表数据库')
        for c in zip(t_list, c_list, b_list):
            cur.execute(f'INSERT OR IGNORE INTO "{typ}" (title, cover_link, box_link) VALUES (?, ?, ?)', c)
        cur.execute(
            f'INSERT OR REPLACE INTO "{typ}" (title, cover_link, box_link, cover_flag, zip_flag) '
            'SELECT title, cover_link, box_link, cover_flag, zip_flag FROM temp_table'
        )
        cur.execute('DROP TABLE temp_table')
        conn.commit()


# 用来统计数据库指定标签页中共有多少条数据
def database_count(typ):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            f'CREATE TABLE IF NOT EXISTS "{typ}" '
            '(title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, cover_flag INTEGER, zip_flag INTEGER)'
        )
        count = cur.execute(f'SELECT COUNT(title) FROM "{typ}"').fetchone()[0]
    return count


def database_load_box(typ):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT title, cover_link, box_link FROM "{typ}" WHERE cover_flag=0 OR cover_flag IS NULL')
        row = cur.fetchone()
    return row


def database_update(typ, name, flag, by_box_link=False):
    if flag not in ('cover_flag', 'zip_flag'):
        raise ValueError(f'无效字段: {flag}')
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        if by_box_link:
            cur.execute(f'UPDATE "{typ}" SET {flag}=1 WHERE box_link=?', (name,))
        else:
            cur.execute(f'UPDATE "{typ}" SET {flag}=1 WHERE title=?', (name,))
        conn.commit()
    print(f"已将 {name} 的 {flag} 设置为 1")


def database_index(table, key):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT title, cover_link, box_link FROM "{table}" '
            'WHERE title LIKE ? AND (cover_flag=0 OR cover_flag IS NULL)',
            (f'%{key}%',),
        )
        row = cur.fetchone()
    return row


# 用来给图片文件末尾添加字符的函数，先转化为bytes写入，注意要用UTF-8
def add_info(container_file, data):
    raw = encode(data, encoding='utf-8')
    if len(raw) <= 1024:
        raw = raw + encode(' ', encoding='utf-8') * (1024 - len(raw))
    else:
        raise Exception("flag data too long")
    with open(container_file, "ab") as f:
        f.write(raw)


# 读取图片末尾1024字节并解析出 box_link
def read_info(path):
    with open(path, "rb") as f:
        container = f.read()
    box_link = decode(container[len(container) - 1024:], encoding="utf-8").rstrip()
    print(box_link)
    print(f'已解析 {os.path.basename(path)} 地址')
    return box_link


def parse_list_page(url):
    resp = SESSION.get(url=url, timeout=20)
    resp.raise_for_status()
    page_tree = etree.HTML(resp.text)
    cover_title_list = page_tree.xpath(
        '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@title'
    )
    cover_link_list = page_tree.xpath(
        '//div[@class="grid"]//ul[@class="cc"]/li/div/a/img/@src'
    )
    box_link_list = page_tree.xpath(
        '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@href'
    )
    return cover_title_list, cover_link_list, box_link_list


if __name__ == '__main__':
    os.makedirs(SAVE_ROOT, exist_ok=True)
    while True:
        func = input(
            "请选择功能：\n"
            "1.新建图集数据库；\n"
            "2.更新图集数据库\n"
            "3.下载连续封面图并将链接写入图片\n"
            "4.下载指定封面图并将链接写入图片\n"
            "5.解析封面图地址并下载同时清空封面图\n"
            "请输入序号:"
        ).strip()
        if func == '1':
            typ_url = url_select()
            p_max = int(page_max(typ_url[1]))
            print(f"本次结果共{p_max}页,每页20本")
            input('请按回车开始下一步...')
            page_min = 1
            while True:
                p = page_min
                try:
                    for p in range(page_min, p_max + 1):
                        titles, covers, boxes = parse_list_page(page_select(typ_url[1], p))
                        database_write_box(titles, covers, boxes, typ_url[0])
                        print(f'第{p}页信息记录完毕，共{p_max}页')
                    break
                except Exception as e:
                    print(f"发生错误：{e}，将从断开处继续获取数据")
                    page_min = p

        elif func == '2':
            typ_url = url_select()
            p_max = int(page_max(typ_url[1]))
            page_update = max(1, p_max - int(database_count(typ_url[0])) // 20)
            print(f"本次结果共{p_max}页,每页20本，与数据库对比后需要更新{page_update}页")
            input('开始请按回车...')
            cover_title_list = []
            cover_link_list = []
            box_link_list = []
            page_min = 1
            while True:
                p = page_min
                try:
                    for p in range(page_min, page_update + 1):
                        titles, covers, boxes = parse_list_page(page_select(typ_url[1], p))
                        cover_title_list.extend(titles)
                        cover_link_list.extend(covers)
                        box_link_list.extend(boxes)
                        print(f'第{p}页信息记录完毕，共{page_update}页')
                    database_update_box(cover_title_list, cover_link_list, box_link_list, typ_url[0])
                    break
                except Exception as e:
                    print(f"发生错误：{e}，将从断开处继续获取数据")
                    page_min = p

        elif func == '3':
            typ_url = url_select()
            temp_dir = os.path.join(SAVE_ROOT, typ_url[0], 'temp')
            os.makedirs(temp_dir, exist_ok=True)
            num = int(input('请表明本次输出的封面图数量:').strip())
            for _ in range(num):
                row = database_load_box(typ_url[0])
                if not row:
                    print('该分类下已无未下载封面图的条目')
                    break
                title, link, box = row
                path = os.path.join(temp_dir, f'{em(title)}.png')
                if pic_download(path, link):
                    add_info(path, box)
                    database_update(typ_url[0], title, 'cover_flag')

        elif func == '4':
            typ_url = url_select()
            temp_dir = os.path.join(SAVE_ROOT, typ_url[0], 'temp')
            os.makedirs(temp_dir, exist_ok=True)
            key = input('请表明本次输出的封面关键词:').strip()
            found = False
            while True:
                row = database_index(typ_url[0], key)
                if not row:
                    break
                found = True
                title, link, box = row
                path = os.path.join(temp_dir, f'{em(title)}.png')
                if pic_download(path, link):
                    add_info(path, box)
                    database_update(typ_url[0], title, 'cover_flag')
            if not found:
                print('该关键词不存在或者已经输出完毕')

        elif func == '5':
            typ_url = url_select()
            temp_dir = os.path.join(SAVE_ROOT, typ_url[0], 'temp')
            if not os.path.exists(temp_dir):
                print(f'目录不存在：{temp_dir}')
                continue
            files = os.listdir(temp_dir)
            for file in files:
                if file.lower().endswith('.png'):
                    title = file[:-4]
                    path = os.path.join(temp_dir, file)
                    box_link = read_info(path)
                    zip_link = get_zip_link(box_link)
                    if zip_link and download_zip(zip_link, title, typ_url[0]):
                        database_update(typ_url[0], box_link, 'zip_flag', by_box_link=True)
                        print('zip文件下载完毕，并删除cover')
                        os.remove(path)
                    else:
                        print(f'跳过未能下载的条目：{title}')
