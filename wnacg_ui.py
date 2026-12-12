#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WNACG 封面筛选 & ZIP 下载管理器 (Web UI 版)
核心工作流：
1. 在「数据库同步」抓取目标分类的图集列表。
2. 进入分类后，在「未缓存」每页读取 20 条并自动并发缓存封面图到 {save_root}/{分类}/temp/*.png
   （末尾嵌入 1024 字节 box_link），同时回填数据库 cover_flag = 1。
3. 通过「删缓存」或批量删除去掉不想下载的封面（仅删 temp 封面，绝不删数据库；误删可点「下载缓存」恢复）。
4. 保留下来的封面集中在「未下载」（已缓存未下载），可单本、批量或一键全部下载为 ZIP（严禁重复下载）。
"""

import collections
import concurrent.futures
import json
import os
import queue
import re
import socket
import sqlite3
import threading
import time
import urllib.parse
import webbrowser
from codecs import decode, encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from lxml import etree

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, 'wnacg-box.db')
CONFIG_PATH = os.path.join(APP_DIR, 'wnacg_ui_config.json')

DEFAULT_CONFIG = {
    'base_url': 'https://www.wnacg.com',
    'proxy_enabled': True,
    'proxy_url': 'http://127.0.0.1:7890',
    'save_root': 'F:/wnacg',
}

CATEGORIES = [
    {'id': '1', 'name': '同人志（汉化）', 'cate_id': 1},
    {'id': '2', 'name': 'CG漫画', 'cate_id': 22},
    {'id': '3', 'name': 'cosplay', 'cate_id': 3},
    {'id': '4', 'name': '单行本（汉化）', 'cate_id': 9},
    {'id': '5', 'name': 'AI画集', 'cate_id': 37},
]
CATEGORY_BY_NAME = {c['name']: c for c in CATEGORIES}

USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0'
)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
        except Exception:
            pass
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def sanitize_filename(name):
    name = (name or '').replace('<em>', '').replace('</em>', '')
    for ch in ['/', ':', '*', '"', '<', '>', '|', '？', '\\', '\\xa0\\xa0', '?']:
        name = name.replace(ch, '')
    return name.strip() or 'untitled'


def ensure_table(conn, table_name):
    if table_name not in CATEGORY_BY_NAME:
        raise ValueError(f'未知分类: {table_name}')
    conn.execute(
        f'CREATE TABLE IF NOT EXISTS "{table_name}" '
        '(title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, cover_flag INTEGER, zip_flag INTEGER)'
    )


def build_cover_meta(box_link):
    raw = encode(box_link or '', encoding='utf-8')
    if len(raw) > 1024:
        raise ValueError('box_link 长度超过 1024 字节')
    return raw + encode(' ', encoding='utf-8') * (1024 - len(raw))


def read_cover_meta(filepath):
    try:
        size = os.path.getsize(filepath)
        if size < 1024:
            return ''
        with open(filepath, 'rb') as f:
            f.seek(-1024, os.SEEK_END)
            tail = f.read(1024)
        text = decode(tail, encoding='utf-8', errors='ignore').rstrip()
        if text.startswith('/') or text.startswith('http'):
            return text
    except Exception:
        pass
    return ''


def detect_image_mime(data, fallback='image/png'):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    if data.startswith(b'GIF8'):
        return 'image/gif'
    return fallback


class AppState:
    def __init__(self):
        self.config = load_config()
        self.lock = threading.Lock()
        self.cover_cache = collections.OrderedDict()
        self.cover_cache_max = 300
        self.logs = collections.deque(maxlen=300)

        self.sync_state = {
            'running': False,
            'stop_requested': False,
            'category': '',
            'mode': '',
            'current_page': 0,
            'total_pages': 0,
            'added_count': 0,
            'message': '空闲',
        }

        self.download_tasks = []
        self.download_task_map = {}
        self.download_queue = queue.Queue()
        self.task_seq = 0

        self.worker = threading.Thread(target=self._download_worker, daemon=True)
        self.worker.start()

    def log(self, msg, level='info'):
        ts = time.strftime('%H:%M:%S')
        with self.lock:
            self.logs.append({'time': ts, 'level': level, 'msg': msg})

    def save_root(self):
        return self.config.get('save_root', DEFAULT_CONFIG['save_root'])

    def category_dir(self, cat_name):
        return os.path.join(self.save_root(), cat_name)

    def temp_dir(self, cat_name):
        return os.path.join(self.save_root(), cat_name, 'temp')

    def zip_filepath(self, cat_name, title):
        return os.path.join(self.category_dir(cat_name), f'{sanitize_filename(title)}.zip')

    def temp_filepath(self, cat_name, title):
        return os.path.join(self.temp_dir(cat_name), f'{sanitize_filename(title)}.png')

    def scan_temp_covers(self, cat_name):
        tdir = self.temp_dir(cat_name)
        by_box = {}
        by_stem = {}
        entries = []
        if not os.path.isdir(tdir):
            return by_box, by_stem, entries
        for fn in sorted(os.listdir(tdir)):
            if not fn.lower().endswith('.png'):
                continue
            fp = os.path.join(tdir, fn)
            if not os.path.isfile(fp):
                continue
            stem = fn[:-4]
            box_link = read_cover_meta(fp)
            by_stem[stem] = fp
            if box_link:
                by_box[box_link] = fp
            entries.append({'filepath': fp, 'stem': stem, 'box_link': box_link})
        return by_box, by_stem, entries

    def find_cached_cover(self, cat_name, title, box_link, by_box=None, by_stem=None):
        if by_box is None or by_stem is None:
            by_box, by_stem, _ = self.scan_temp_covers(cat_name)
        if box_link and box_link in by_box:
            return by_box[box_link]
        stem = sanitize_filename(title)
        if stem in by_stem:
            return by_stem[stem]
        return None

    def make_session(self):
        s = requests.Session()
        s.headers.update({'User-Agent': USER_AGENT})
        s.trust_env = False
        cfg = self.config
        if cfg.get('proxy_enabled') and cfg.get('proxy_url'):
            p = cfg['proxy_url'].strip()
            s.proxies.update({'http': p, 'https': p})
        return s

    def base_url(self):
        return self.config.get('base_url', DEFAULT_CONFIG['base_url']).rstrip('/')

    def category_url(self, cat_name, page=None):
        cate_id = CATEGORY_BY_NAME[cat_name]['cate_id']
        if page is None or page <= 1:
            return f'{self.base_url()}/albums-index-cate-{cate_id}.html'
        return f'{self.base_url()}/albums-index-page-{page}-cate-{cate_id}.html'

    def fetch_cover_bytes(self, raw_url):
        if not raw_url:
            return None, None
        url = ('https:' + raw_url) if raw_url.startswith('//') else (
            (self.base_url() + raw_url) if raw_url.startswith('/') else raw_url
        )
        with self.lock:
            if url in self.cover_cache:
                self.cover_cache.move_to_end(url)
                return self.cover_cache[url]
        session = self.make_session()
        resp = session.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.content
        ctype = resp.headers.get('content-type') or detect_image_mime(data)
        with self.lock:
            self.cover_cache[url] = (data, ctype)
            if len(self.cover_cache) > self.cover_cache_max:
                self.cover_cache.popitem(last=False)
        return data, ctype

    def cache_single_cover(self, cat_name, title, cover_link, box_link, force=False):
        """下载封面图到 temp 并末尾写入 1024 字节 box_link，同时回填数据库 cover_flag=1"""
        tdir = self.temp_dir(cat_name)
        os.makedirs(tdir, exist_ok=True)
        fp = self.temp_filepath(cat_name, title)
        if force or not os.path.exists(fp):
            if not cover_link:
                with sqlite3.connect(DB_PATH) as conn:
                    ensure_table(conn, cat_name)
                    row = conn.execute(
                        f'SELECT cover_link FROM "{cat_name}" WHERE box_link=? OR title=? LIMIT 1',
                        (box_link, title),
                    ).fetchone()
                    if row and row[0]:
                        cover_link = row[0]
            data, _ = self.fetch_cover_bytes(cover_link)
            if not data:
                return False
            meta = build_cover_meta(box_link)
            tmp_fp = fp + '.part'
            with open(tmp_fp, 'wb') as f:
                f.write(data)
                f.write(meta)
            os.replace(tmp_fp, fp)

        with sqlite3.connect(DB_PATH) as conn:
            ensure_table(conn, cat_name)
            conn.execute(
                f'UPDATE "{cat_name}" SET cover_flag=1 WHERE box_link=? OR title=?',
                (box_link, title),
            )
            conn.commit()
        return True

    def is_downloaded_or_active(self, cat_name, title, box_link):
        if os.path.exists(self.zip_filepath(cat_name, title)):
            return True, '本地已存在 ZIP 文件'
        with sqlite3.connect(DB_PATH) as conn:
            ensure_table(conn, cat_name)
            row = conn.execute(
                f'SELECT zip_flag FROM "{cat_name}" WHERE box_link=? OR title=? LIMIT 1',
                (box_link, title),
            ).fetchone()
            if row and row[0] == 1:
                return True, '数据库已标记为已下载'
        with self.lock:
            for t in self.download_tasks:
                if t['category'] == cat_name and (t['box_link'] == box_link or t['title'] == title):
                    if t['status'] in ('queued', 'resolving', 'downloading', 'done'):
                        return True, '已在下载队列或已完成'
        return False, ''

    def get_zip_link(self, session, box_link):
        b_url = box_link if box_link.startswith('http') else self.base_url() + box_link
        box_resp = session.get(b_url, timeout=20)
        box_resp.raise_for_status()
        box_tree = etree.HTML(box_resp.text)

        zp = box_tree.xpath('//*[@id="ads"]/a/@href')
        if not zp:
            zp = box_tree.xpath('//a[contains(@href, "download-index-aid")]/@href')
        if not zp:
            raise ValueError('详情页未找到下载入口')

        zp_url = zp[0] if zp[0].startswith('http') else self.base_url() + zp[0]
        dl_resp = session.get(zp_url, timeout=20)
        dl_resp.raise_for_status()
        dl_html = dl_resp.text
        dl_tree = etree.HTML(dl_html)

        zip_lnk = dl_tree.xpath('//*[@id="download-area"]//a[@class="ads"]/@href')
        if not zip_lnk:
            zip_lnk = dl_tree.xpath('//*[@id="adsbox"]/a[1]/@href')
        if zip_lnk:
            raw = zip_lnk[0]
            return ('https:' + raw) if raw.startswith('//') else raw

        api_match = re.search(r'WORKER_API:\s*"([^"]+)"', dl_html)
        key_match = re.search(r'FILE_KEY:\s*"([^"]+)"', dl_html)
        name_match = re.search(r'FILE_NAME:\s*"([^"]+)"', dl_html)
        if api_match and key_match:
            api_resp = session.post(
                api_match.group(1),
                json={
                    'file_key': key_match.group(1),
                    'file_name': name_match.group(1) if name_match else 'archive.zip',
                },
                timeout=20,
            )
            api_data = api_resp.json()
            if api_data.get('success') and api_data.get('url'):
                return api_data['url']

        if dl_tree.xpath('//*[@id="ch-wrap"]'):
            raise ValueError('该条目为合集（多章节），暂不支持整本 ZIP 下载')

        raise ValueError('下载页未找到有效的 ZIP 链接')

    def enqueue_download(self, category, title, box_link, temp_cover_path=None):
        dup, _ = self.is_downloaded_or_active(category, title, box_link)
        if dup:
            return None, '请勿重复下载'

        with self.lock:
            self.task_seq += 1
            tid = self.task_seq
            task = {
                'id': tid,
                'category': category,
                'title': title,
                'box_link': box_link,
                'temp_cover_path': temp_cover_path or self.find_cached_cover(category, title, box_link),
                'status': 'queued',
                'progress': 0.0,
                'downloaded': 0,
                'total': 0,
                'speed': 0.0,
                'error': '',
                'filepath': '',
                'created_at': time.strftime('%H:%M:%S'),
            }
            self.download_tasks.insert(0, task)
            self.download_task_map[tid] = task
        self.download_queue.put(tid)
        self.log(f'加入下载队列：[{category}] {title}')
        return task, ''

    def _download_worker(self):
        while True:
            tid = self.download_queue.get()
            task = self.download_task_map.get(tid)
            if not task:
                continue
            try:
                self._run_download_task(task)
            except Exception as e:
                with self.lock:
                    task['status'] = 'error'
                    task['error'] = str(e)
                    task['speed'] = 0.0
                # 标记为「需手动」(zip_flag = -1)，保留 temp 封面便于用户手动下载或删缓存
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        ensure_table(conn, task['category'])
                        conn.execute(
                            f'UPDATE "{task["category"]}" SET zip_flag=-1 '
                            'WHERE (box_link=? OR title=?) AND (zip_flag IS NULL OR zip_flag != 1)',
                            (task['box_link'], task['title']),
                        )
                        conn.commit()
                except Exception:
                    pass
                self.log(f'下载失败（已标记需手动）：{task["title"]} -> {e}', 'error')

    def _run_download_task(self, task):
        session = self.make_session()
        with self.lock:
            task['status'] = 'resolving'
            task['error'] = ''

        zip_url = None
        last_err = None
        for _ in range(3):
            try:
                zip_url = self.get_zip_link(session, task['box_link'])
                break
            except Exception as e:
                last_err = e
                if '合集' in str(e):
                    raise
                time.sleep(1)
        if not zip_url:
            raise last_err or ValueError('解析 ZIP 链接失败')

        save_dir = self.category_dir(task['category'])
        os.makedirs(save_dir, exist_ok=True)
        filepath = self.zip_filepath(task['category'], task['title'])
        if os.path.exists(filepath):
            raise ValueError('请勿重复下载')

        with self.lock:
            task['status'] = 'downloading'
            task['filepath'] = filepath

        with session.get(zip_url, stream=True, timeout=30) as resp:
            resp.raise_for_status()
            total_size = int(resp.headers.get('content-length', 0))
            with self.lock:
                task['total'] = total_size
                task['downloaded'] = 0
                task['progress'] = 0.0

            downloaded = 0
            last_t = time.time()
            last_bytes = 0
            part_path = filepath + '.part'
            with open(part_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=524288):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if now - last_t >= 0.3:
                        spd = (downloaded - last_bytes) / max(now - last_t, 1e-6)
                        last_t = now
                        last_bytes = downloaded
                        with self.lock:
                            task['downloaded'] = downloaded
                            task['speed'] = spd
                            task['progress'] = (100.0 * downloaded / total_size) if total_size > 0 else 0.0

            if total_size > 0 and downloaded != total_size:
                try:
                    os.remove(part_path)
                except Exception:
                    pass
                raise IOError(f'文件不完整 ({downloaded}/{total_size})')
            os.replace(part_path, filepath)

        with sqlite3.connect(DB_PATH) as conn:
            ensure_table(conn, task['category'])
            conn.execute(
                f'UPDATE "{task["category"]}" SET zip_flag=1, cover_flag=1 WHERE box_link=? OR title=?',
                (task['box_link'], task['title']),
            )
            conn.commit()

        temp_fp = task.get('temp_cover_path') or self.find_cached_cover(task['category'], task['title'], task['box_link'])
        if temp_fp and os.path.exists(temp_fp):
            try:
                os.remove(temp_fp)
            except Exception:
                pass

        with self.lock:
            task['downloaded'] = task['total'] or downloaded
            task['progress'] = 100.0
            task['speed'] = 0.0
            task['status'] = 'done'
        self.log(f'下载完成并清理封面缓存：{task["title"]}', 'success')

    def start_sync(self, category, mode='incremental', start_page=1, end_page=None):
        with self.lock:
            if self.sync_state['running']:
                raise RuntimeError('当前已有同步任务正在运行')
            self.sync_state.update({
                'running': True,
                'stop_requested': False,
                'category': category,
                'mode': mode,
                'current_page': 0,
                'total_pages': 0,
                'added_count': 0,
                'message': '正在获取总页数...',
            })

        threading.Thread(
            target=self._run_sync,
            args=(category, mode, start_page, end_page),
            daemon=True,
        ).start()

    def stop_sync(self):
        with self.lock:
            if self.sync_state['running']:
                self.sync_state['stop_requested'] = True
                self.sync_state['message'] = '正在停止...'

    def _run_sync(self, category, mode, start_page, end_page):
        session = self.make_session()
        try:
            index_url = self.category_url(category, 1)
            resp = session.get(index_url, timeout=20)
            resp.raise_for_status()
            tree = etree.HTML(resp.text)
            pages = tree.xpath('//*[@id="bodywrap"]/div[2]/div[2]/div/a/text()')
            if not pages:
                raise ValueError('无法解析分页信息，请检查网络与域名')
            p_max = int(pages[-1])

            with sqlite3.connect(DB_PATH) as conn:
                ensure_table(conn, category)
                existing_count = conn.execute(f'SELECT COUNT(*) FROM "{category}"').fetchone()[0]

            if mode == 'incremental':
                s_page = 1
                e_page = max(1, p_max - existing_count // 20)
                if end_page:
                    e_page = min(p_max, int(end_page))
            else:
                s_page = max(1, int(start_page or 1))
                e_page = min(p_max, int(end_page or p_max))

            total_to_crawl = max(0, e_page - s_page + 1)
            with self.lock:
                self.sync_state['total_pages'] = total_to_crawl
                self.sync_state['message'] = f'站点共 {p_max} 页，本次抓取第 {s_page} ~ {e_page} 页'
            self.log(f'开始同步 [{category}]：第 {s_page} ~ {e_page} 页（站点总计 {p_max} 页）')

            added = 0
            done_pages = 0
            for p in range(s_page, e_page + 1):
                with self.lock:
                    if self.sync_state['stop_requested']:
                        self.sync_state['message'] = f'已手动停止（完成 {done_pages}/{total_to_crawl} 页，新增 {added} 条）'
                        self.log(f'同步已停止：[{category}]', 'warn')
                        return

                url = self.category_url(category, p)
                r = session.get(url, timeout=20)
                r.raise_for_status()
                pt = etree.HTML(r.text)
                titles = pt.xpath('//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@title')
                covers = pt.xpath('//div[@class="grid"]//ul[@class="cc"]/li/div/a/img/@src')
                boxes = pt.xpath('//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@href')

                with sqlite3.connect(DB_PATH) as conn:
                    ensure_table(conn, category)
                    cur = conn.cursor()
                    for row in zip(titles, covers, boxes):
                        cur.execute(
                            f'INSERT OR IGNORE INTO "{category}" (title, cover_link, box_link) VALUES (?, ?, ?)',
                            row,
                        )
                        if cur.rowcount > 0:
                            added += 1
                    conn.commit()

                done_pages += 1
                with self.lock:
                    self.sync_state['current_page'] = done_pages
                    self.sync_state['added_count'] = added
                    self.sync_state['message'] = f'第 {p} 页完成（{done_pages}/{total_to_crawl}），新增 {added} 条'

            with self.lock:
                self.sync_state['message'] = f'同步完成！共扫描 {done_pages} 页，新增 {added} 条'
            self.log(f'同步完成 [{category}]：扫描 {done_pages} 页，新增 {added} 条', 'success')
        except Exception as e:
            with self.lock:
                self.sync_state['message'] = f'同步出错：{e}'
            self.log(f'同步失败 [{category}]：{e}', 'error')
        finally:
            with self.lock:
                self.sync_state['running'] = False
                self.sync_state['stop_requested'] = False


STATE = AppState()


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>WNACG 封面筛选 &amp; ZIP 下载管理器</title>
<style>
  :root {
    --bg: #0b0e14;
    --bg-elev: #121722;
    --bg-card: #171d2b;
    --bg-hover: #1e2638;
    --border: rgba(255,255,255,0.09);
    --text: #e8edf7;
    --text-muted: #94a0b5;
    --accent: #6366f1;
    --accent-hover: #818cf8;
    --accent-soft: rgba(99,102,241,0.18);
    --success: #22c55e;
    --warn: #f59e0b;
    --danger: #ef4444;
    --shadow: 0 14px 36px rgba(0,0,0,0.48);
    --radius: 14px;
  }
  [data-theme="light"] {
    --bg: #f3f5f9;
    --bg-elev: #ffffff;
    --bg-card: #ffffff;
    --bg-hover: #f1f5f9;
    --border: rgba(15,23,42,0.10);
    --text: #0f172a;
    --text-muted: #64748b;
    --accent: #4f46e5;
    --accent-hover: #4338ca;
    --accent-soft: rgba(79,70,229,0.10);
    --shadow: 0 10px 28px rgba(15,23,42,0.10);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--text);
    display: flex; height: 100vh; overflow: hidden; font-size: 16px;
  }
  .sidebar {
    width: 288px; flex-shrink: 0;
    background: var(--bg-elev); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; padding: 20px 16px 16px; gap: 18px;
  }
  .brand { display: flex; align-items: center; justify-content: space-between; padding: 4px 6px; }
  .brand-left { display: flex; align-items: center; gap: 11px; }
  .brand-logo {
    width: 38px; height: 38px; border-radius: 11px;
    background: linear-gradient(135deg, #6366f1, #ec4899);
    display: grid; place-items: center; color: #fff; font-weight: 800; font-size: 18px;
    box-shadow: 0 4px 14px rgba(99,102,241,0.4);
  }
  .brand-title { font-weight: 700; font-size: 17px; }
  .brand-sub { font-size: 13px; color: var(--text-muted); }
  .icon-btn {
    width: 36px; height: 36px; border-radius: 10px;
    border: 1px solid var(--border); background: transparent;
    color: var(--text); cursor: pointer; display: grid; place-items: center; font-size: 18px;
  }
  .icon-btn:hover { background: var(--bg-hover); }
  .nav-section-title {
    font-size: 13px; text-transform: uppercase; letter-spacing: 0.6px;
    color: var(--text-muted); padding: 0 10px 7px; font-weight: 700;
  }
  .nav-list, .cat-scroll { display: flex; flex-direction: column; gap: 5px; }
  .cat-scroll { flex: 1; overflow-y: auto; }
  .sidebar-footer {
    border-top: 1px solid var(--border);
    padding-top: 12px;
    margin-top: auto;
  }
  .nav-item {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 11px 13px; border-radius: 11px; cursor: pointer;
    color: var(--text-muted); transition: all .15s; border: 1px solid transparent;
    user-select: none; font-size: 15.5px;
  }
  .nav-item:hover { background: var(--bg-hover); color: var(--text); }
  .nav-item.active {
    background: var(--accent-soft); color: var(--accent-hover);
    border-color: rgba(99,102,241,0.32); font-weight: 700;
  }
  .pill {
    font-size: 12.5px; padding: 2px 8px; border-radius: 999px;
    background: var(--bg-hover); color: var(--text-muted); font-weight: 700;
  }
  .pill-amber { background: rgba(245,158,11,0.20); color: #fbbf24; }
  .nav-item.active .pill { background: var(--accent); color: #fff; }

  .main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
  .topbar {
    padding: 15px 26px; border-bottom: 1px solid var(--border);
    background: var(--bg-elev); display: flex; align-items: center;
    justify-content: space-between; gap: 14px; flex-wrap: wrap;
  }
  .topbar-title { font-size: 20px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  .search-wrap { display: flex; align-items: center; gap: 10px; flex: 1; max-width: 520px; }
  .input {
    width: 100%; padding: 10px 14px; border-radius: 11px;
    border: 1px solid var(--border); background: var(--bg);
    color: var(--text); outline: none; font-size: 15px;
  }
  .input:focus { border-color: var(--accent); }
  .btn {
    padding: 10px 16px; border-radius: 11px; border: 1px solid var(--border);
    background: var(--bg-card); color: var(--text); cursor: pointer;
    font-size: 15px; font-weight: 600; transition: all .15s;
    display: inline-flex; align-items: center; gap: 6px; white-space: nowrap;
  }
  .btn:hover:not(:disabled) { background: var(--bg-hover); }
  .btn:disabled { opacity: 0.36; cursor: not-allowed; }
  .btn-primary { background: var(--accent); border-color: transparent; color: #fff; }
  .btn-primary:hover:not(:disabled) { background: var(--accent-hover); }
  .btn-success { background: rgba(34,197,94,0.18); color: #4ade80; border-color: rgba(34,197,94,0.36); }
  .btn-success:hover:not(:disabled) { background: rgba(34,197,94,0.30); }
  .btn-warn { background: rgba(245,158,11,0.18); color: #fbbf24; border-color: rgba(245,158,11,0.36); }
  .btn-warn:hover:not(:disabled) { background: rgba(245,158,11,0.30); }
  .btn-danger { background: rgba(239,68,68,0.18); color: #f87171; border-color: rgba(239,68,68,0.36); }
  .btn-danger:hover:not(:disabled) { background: rgba(239,68,68,0.30); }
  .btn-sm { padding: 7px 12px; font-size: 14px; border-radius: 9px; }

  .content { flex: 1; overflow-y: auto; padding: 20px 26px 104px; }

  .toolbar {
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 14px; flex-wrap: wrap; gap: 10px;
  }
  .seg-group { display: flex; gap: 8px; flex-wrap: wrap; }
  .seg-btn {
    padding: 8px 16px; border-radius: 999px; border: 1px solid var(--border);
    background: transparent; color: var(--text-muted); cursor: pointer; font-size: 15px; font-weight: 600;
    transition: all .15s;
  }
  .seg-btn:hover { background: var(--bg-hover); color: var(--text); }
  .seg-btn.active { background: var(--accent); color: #fff; border-color: transparent; }

  .cache-banner {
    display: none; align-items: center; justify-content: space-between;
    padding: 11px 16px; border-radius: 11px; margin-bottom: 16px;
    background: var(--accent-soft); border: 1px solid rgba(99,102,241,0.34);
    font-size: 14.5px; font-weight: 600; color: var(--accent-hover);
  }
  .cache-banner.show { display: flex; }

  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(242px, 1fr));
    gap: 18px;
  }
  .card {
    background: var(--bg-card); border: 1px solid var(--border);
    border-radius: var(--radius); overflow: hidden;
    display: flex; flex-direction: column;
    transition: transform .16s, box-shadow .16s, border-color .16s, opacity .16s;
    position: relative; user-select: none;
  }
  .card:hover { transform: translateY(-2px); box-shadow: var(--shadow); border-color: rgba(99,102,241,0.42); }
  .card.selected { border-color: #f87171; box-shadow: 0 0 0 2px rgba(239,68,68,0.32); }
  .card.deleted-soft { opacity: 0.62; border-style: dashed; }
  .cover-box {
    aspect-ratio: 3 / 4;
    background: linear-gradient(135deg, rgba(99,102,241,0.08), rgba(236,72,153,0.06));
    position: relative; overflow: hidden; cursor: pointer;
  }
  .cover-box img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .22s; }
  .card:hover .cover-box img { transform: scale(1.03); }
  .card-check {
    position: absolute; top: 10px; left: 10px; z-index: 3;
    width: 28px; height: 28px; border-radius: 8px;
    background: rgba(11,14,20,0.74); border: 2px solid rgba(255,255,255,0.6);
    display: grid; place-items: center; color: #fff; font-size: 15px; font-weight: 800;
    backdrop-filter: blur(6px);
  }
  .card.selected .card-check { background: #ef4444; border-color: #ef4444; }
  .badges {
    position: absolute; top: 10px; right: 10px; z-index: 2;
    display: flex; flex-direction: column; gap: 5px; align-items: flex-end;
  }
  .badge { font-size: 12.5px; font-weight: 700; padding: 3px 9px; border-radius: 7px; backdrop-filter: blur(6px); }
  .badge-zip { background: rgba(34,197,94,0.92); color: #fff; }
  .badge-manual { background: rgba(239,68,68,0.95); color: #fff; }
  .badge-cached { background: rgba(245,158,11,0.94); color: #fff; }
  .badge-uncached { background: rgba(100,116,139,0.88); color: #fff; }
  .badge-removed { background: rgba(71,85,105,0.9); color: #e2e8f0; }
  .card-body { padding: 12px 13px 13px; display: flex; flex-direction: column; gap: 10px; flex: 1; }
  .card-title {
    font-size: 14.5px; line-height: 1.42; font-weight: 600;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; min-height: 41px;
  }
  .card-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 7px; margin-top: auto; }
  .card-actions .btn { justify-content: center; padding: 7px 6px; font-size: 13.5px; }
  .card-actions .btn-full { grid-column: 1 / -1; }

  .pager { display: flex; align-items: center; justify-content: center; gap: 12px; margin-top: 24px; }

  .batch-bar {
    position: fixed; bottom: 22px; left: 50%; transform: translateX(-50%);
    background: var(--bg-elev); border: 1.5px solid rgba(99,102,241,0.5);
    box-shadow: var(--shadow); border-radius: 999px;
    padding: 12px 22px; display: none; align-items: center; gap: 12px; z-index: 50;
  }
  .batch-bar.show { display: flex; }

  .panel {
    background: var(--bg-card); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 24px; margin-bottom: 20px;
  }
  .panel h3 { font-size: 18px; margin-bottom: 16px; display: flex; align-items: center; justify-content: space-between; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; }
  .field { display: flex; flex-direction: column; gap: 7px; }
  .field label { font-size: 14.5px; color: var(--text-muted); font-weight: 600; }
  .progress-track { width: 100%; height: 11px; border-radius: 999px; background: var(--bg-hover); overflow: hidden; margin: 12px 0; }
  .progress-fill { height: 100%; background: linear-gradient(90deg, #6366f1, #ec4899); border-radius: 999px; transition: width .25s ease; width: 0%; }

  .task-item { border: 1px solid var(--border); border-radius: 12px; padding: 15px 17px; margin-bottom: 12px; background: var(--bg); }
  .task-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .task-title { font-weight: 600; font-size: 15.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .task-meta { font-size: 14px; color: var(--text-muted); display: flex; gap: 16px; margin-top: 8px; flex-wrap: wrap; }
  .status-dot { font-size: 13.5px; font-weight: 700; padding: 3px 10px; border-radius: 7px; }
  .st-queued { background: var(--bg-hover); color: var(--text-muted); }
  .st-resolving { background: rgba(245,158,11,0.18); color: #fbbf24; }
  .st-downloading { background: var(--accent-soft); color: var(--accent-hover); }
  .st-done { background: rgba(34,197,94,0.18); color: #4ade80; }
  .st-error { background: rgba(239,68,68,0.18); color: #f87171; }

  .log-box {
    background: #080a0f; color: #cbd5e1; border-radius: 11px;
    padding: 14px 16px; font-family: Consolas, monospace; font-size: 13.5px;
    max-height: 300px; overflow-y: auto; line-height: 1.7; border: 1px solid var(--border);
  }
  .log-error { color: #f87171; }
  .log-success { color: #4ade80; }
  .log-warn { color: #fbbf24; }

  /* 居中显眼提示 / 警告弹窗 */
  .center-alert-mask {
    position: fixed; inset: 0; z-index: 200;
    display: none; align-items: center; justify-content: center;
    background: rgba(0, 0, 0, 0.35);
    backdrop-filter: blur(3px);
    pointer-events: auto;
  }
  .center-alert-mask.show { display: flex; animation: fadeIn .14s ease; }
  .center-alert-box {
    min-width: 320px; max-width: 520px;
    background: var(--bg-elev);
    border: 2px solid var(--accent);
    border-radius: 18px;
    padding: 24px 30px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.65);
    text-align: center;
    display: flex; flex-direction: column; align-items: center; gap: 12px;
  }
  .center-alert-box.warn { border-color: #f59e0b; }
  .center-alert-box.danger { border-color: #ef4444; }
  .center-alert-box.success { border-color: #22c55e; }
  .center-alert-icon { font-size: 34px; line-height: 1; }
  .center-alert-msg { font-size: 18px; font-weight: 700; line-height: 1.5; color: var(--text); }
  .center-alert-box.warn .center-alert-msg { color: #fbbf24; }
  .center-alert-box.danger .center-alert-msg { color: #f87171; }
  .center-alert-box.success .center-alert-msg { color: #4ade80; }
  .center-alert-sub { font-size: 13px; color: var(--text-muted); }
  @keyframes fadeIn { from { opacity: 0; transform: scale(0.95); } to { opacity: 1; transform: scale(1); } }

  /* 使用说明步骤卡片 */
  .guide-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 16px; margin-bottom: 18px; }
  .guide-step {
    background: var(--bg); border: 1px solid var(--border); border-radius: 13px;
    padding: 18px 20px; display: flex; flex-direction: column; gap: 8px;
  }
  .guide-num {
    width: 30px; height: 30px; border-radius: 9px; background: var(--accent); color: #fff;
    display: grid; place-items: center; font-weight: 800; font-size: 15px;
  }
  .guide-step h4 { font-size: 16.5px; font-weight: 700; }
  .guide-step p { font-size: 14.5px; color: var(--text-muted); line-height: 1.65; }
  .guide-rules { list-style: none; display: flex; flex-direction: column; gap: 10px; font-size: 15px; line-height: 1.6; }
  .guide-rules li { padding: 10px 14px; border-radius: 10px; background: var(--bg); border: 1px solid var(--border); }

  .empty { text-align: center; padding: 60px 20px; color: var(--text-muted); font-size: 16px; }
  .hint { font-size: 13.5px; color: var(--text-muted); }
</style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-left">
        <div class="brand-logo">W</div>
        <div>
          <div class="brand-title">WNACG Manager</div>
          <div class="brand-sub">封面筛选 &amp; ZIP 下载</div>
        </div>
      </div>
      <button class="icon-btn" id="themeBtn" title="切换明暗主题">◐</button>
    </div>

    <div>
      <div class="nav-section-title">工作台</div>
      <div class="nav-list">
        <div class="nav-item active" data-view="gallery"><span>封面筛选</span></div>
        <div class="nav-item" data-view="sync"><span>数据库同步</span><span class="pill" id="syncPill">空闲</span></div>
        <div class="nav-item" data-view="tasks"><span>下载队列</span><span class="pill" id="taskPill">0</span></div>
        <div class="nav-item" data-view="settings"><span>网络与设置</span></div>
      </div>
    </div>

    <div style="flex:1; display:flex; flex-direction:column; min-height:0;">
      <div class="nav-section-title">图集分类</div>
      <div class="cat-scroll" id="categoryList"></div>
    </div>

    <div class="sidebar-footer">
      <div class="nav-item" data-view="guide"><span>📖 使用说明</span></div>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="topbar-title" id="topTitle">封面筛选</div>
      <div class="search-wrap" id="searchWrap">
        <input class="input" id="searchInput" placeholder="输入关键词搜索当前分类（回车搜索）..." />
        <button class="btn btn-primary" id="searchBtn">搜索</button>
      </div>
    </header>

    <div class="content">
      <!-- Gallery View -->
      <section id="view-gallery">
        <div class="toolbar">
          <div class="seg-group" id="filterGroup">
            <button class="seg-btn active" data-filter="cached">已缓存</button>
            <button class="seg-btn" data-filter="uncached">未缓存</button>
            <button class="seg-btn" data-filter="undownloaded">未下载</button>
            <button class="seg-btn" data-filter="downloaded">已下载</button>
            <button class="seg-btn" data-filter="manual">需手动</button>
          </div>
          <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
            <button class="btn btn-success" id="downloadAllTempBtn" title="将当前分类 temp 中所有未删除且未下载的封面加入 ZIP 下载队列">一键下载剩余封面 ZIP</button>
          </div>
        </div>

        <div class="toolbar" style="margin-bottom:16px;">
          <div style="display:flex; gap:12px; align-items:center; flex-wrap:wrap;">
            <span id="resultStats" style="font-size:14.5px; color:var(--text-muted); font-weight:600;"></span>
            <span class="hint">单击选中 · Shift+单击连选 · Delete 批量删缓存 · Esc 清空</span>
          </div>
          <div style="display:flex; gap:8px; flex-wrap:wrap;">
            <button class="btn btn-sm" id="selectDeletableBtn">全选可删缓存</button>
            <button class="btn btn-sm" id="invertSelectBtn">反选本页</button>
            <button class="btn btn-sm" id="clearSelectBtn">清空选择</button>
          </div>
        </div>

        <div class="cache-banner" id="cacheBanner">
          <span id="cacheBannerText">正在自动缓存本页未缓存封面到 temp 目录...</span>
        </div>

        <div class="grid" id="galleryGrid"></div>
        <div class="pager" id="pager"></div>
      </section>

      <!-- Sync View -->
      <section id="view-sync" style="display:none;">
        <div class="panel">
          <h3><span>同步当前分类：<b id="syncCatName"></b></span></h3>
          <div class="form-grid">
            <div class="field">
              <label>同步模式</label>
              <select class="input" id="syncMode">
                <option value="incremental">增量更新（自动按库内数量计算更新页数）</option>
                <option value="range">自定义页码范围抓取</option>
              </select>
            </div>
            <div class="field">
              <label>起始页（自定义模式生效）</label>
              <input class="input" type="number" id="syncStart" value="1" min="1" />
            </div>
            <div class="field">
              <label>结束页（留空自动计算）</label>
              <input class="input" type="number" id="syncEnd" placeholder="留空自动" min="1" />
            </div>
          </div>
          <div style="margin-top:18px; display:flex; gap:12px;">
            <button class="btn btn-primary" id="startSyncBtn">开始同步</button>
            <button class="btn btn-danger" id="stopSyncBtn" disabled>停止同步</button>
          </div>
          <div style="margin-top:20px;">
            <div style="display:flex; justify-content:space-between; font-size:14.5px; color:var(--text-muted);">
              <span id="syncMsg">空闲</span>
              <span id="syncPct">0%</span>
            </div>
            <div class="progress-track"><div class="progress-fill" id="syncBar"></div></div>
          </div>
        </div>
        <div class="panel">
          <h3><span>运行日志</span></h3>
          <div class="log-box" id="syncLogs"></div>
        </div>
      </section>

      <!-- Tasks View -->
      <section id="view-tasks" style="display:none;">
        <div class="panel">
          <h3>
            <span>ZIP 下载队列</span>
            <div style="display:flex; gap:10px;">
              <button class="btn btn-success btn-sm" id="scanTempBtn">扫描当前分类 temp 剩余封面并下载</button>
              <button class="btn btn-sm" id="clearDoneBtn">清理已完成</button>
            </div>
          </h3>
          <div id="taskList"></div>
        </div>
        <div class="panel">
          <h3><span>运行日志</span></h3>
          <div class="log-box" id="taskLogs"></div>
        </div>
      </section>

      <!-- Settings View -->
      <section id="view-settings" style="display:none;">
        <div class="panel">
          <h3><span>网络与路径配置</span></h3>
          <div class="form-grid">
            <div class="field">
              <label>站点域名</label>
              <input class="input" id="cfgBaseUrl" />
            </div>
            <div class="field">
              <label>ZIP 与 temp 缓存保存根目录</label>
              <input class="input" id="cfgSaveRoot" />
            </div>
            <div class="field">
              <label>本地代理地址（HTTP）</label>
              <input class="input" id="cfgProxyUrl" placeholder="http://127.0.0.1:7890" />
            </div>
            <div class="field">
              <label>启用代理</label>
              <select class="input" id="cfgProxyEnabled">
                <option value="true">开启</option>
                <option value="false">关闭（直连）</option>
              </select>
            </div>
          </div>
          <div style="margin-top:18px; display:flex; gap:12px; align-items:center; flex-wrap:wrap;">
            <button class="btn btn-primary" id="saveCfgBtn">保存设置</button>
            <button class="btn" id="testNetBtn">测试连通性</button>
            <span id="testNetMsg" style="font-size:14.5px; color:var(--text-muted);"></span>
          </div>
        </div>
      </section>

      <!-- Guide View -->
      <section id="view-guide" style="display:none;">
        <div class="panel">
          <h3><span>使用流程（4 步完成筛选与下载）</span></h3>
          <div class="guide-grid">
            <div class="guide-step">
              <div class="guide-num">1</div>
              <h4>同步数据库</h4>
              <p>先在左侧选中目标分类，进入<b>「数据库同步」</b>抓取图集列表（支持增量更新或指定页码范围）。</p>
            </div>
            <div class="guide-step">
              <div class="guide-num">2</div>
              <h4>自动缓存封面</h4>
              <p>切回<b>「封面筛选」</b>并点<b>「未缓存」</b>，系统会自动将当前页 20 张封面缓存到对应分类的 <code>temp</code> 文件夹（末尾写入原站网址）并回填数据库标记。</p>
            </div>
            <div class="guide-step">
              <div class="guide-num">3</div>
              <h4>删除不想下载的封面</h4>
              <p>在<b>「已缓存」</b>或<b>「未下载」</b>中浏览封面：点击<b>「删缓存」</b>或勾选后批量删除。<b>删除仅移除 temp 封面，绝不删除数据库</b>；若误删，直接点<b>「下载缓存」</b>即可立即恢复。</p>
            </div>
            <div class="guide-step">
              <div class="guide-num">4</div>
              <h4>下载保留的 ZIP</h4>
              <p>筛选完后，在<b>「未下载」</b>（即已缓存且未下载）中点击单本<b>「下ZIP」</b>，或点击右上角<b>「一键下载剩余封面 ZIP」</b>，下载完成后会自动清理对应 temp 封面。</p>
            </div>
          </div>
        </div>

        <div class="panel">
          <h3><span>筛选逻辑与快捷操作</span></h3>
          <ul class="guide-rules">
            <li><b>五个筛选项含义：</b><b>已缓存</b> = 当前存在于 <code>temp</code> 的封面；<b>未缓存</b> = 数据库尚未缓存过的条目（打开自动缓存本页 20 条）；<b>未下载</b> = 已缓存且未下载 ZIP 的条目；<b>已下载</b> = 已完成 ZIP 下载的条目；<b>需手动</b> = 自动下载出错的条目（带红色角标，可点「原站」手动下载，也可直接「删缓存」）。</li>
            <li><b>删除保护规则：</b>未缓存封面和已下载项目<b>禁止删除</b>；需手动项目允许删除封面缓存；删除动作只删 <code>temp/*.png</code>，数据库永不删记录。</li>
            <li><b>防重复下载：</b>已下载或在队列中的条目禁止再次下载，触发时会在屏幕正中弹出<b>「请勿重复下载」</b>提醒（按 <b>Enter</b> 键即可快速关闭弹窗）。</li>
            <li><b>高效多选快捷键：</b>单击封面勾选 · <b>Shift + 单击</b> 连续区间多选 · <b>Delete</b> 批量删除选中缓存 · <b>Esc</b> 清空选择。</li>
          </ul>
        </div>
      </section>
    </div>
  </main>

  <div class="batch-bar" id="batchBar">
    <span id="batchCount" style="font-weight:700; font-size:15px;">已选 0 项</span>
    <button class="btn btn-danger btn-sm" id="batchDeleteBtn">批量删除缓存</button>
    <button class="btn btn-warn btn-sm" id="batchCacheBtn">批量下载缓存</button>
    <button class="btn btn-primary btn-sm" id="batchDownloadBtn">批量下载 ZIP</button>
    <button class="btn btn-sm" id="batchClearBtn">取消选择</button>
  </div>

  <!-- 界面正中提示/警告 -->
  <div class="center-alert-mask" id="centerAlertMask">
    <div class="center-alert-box" id="centerAlertBox">
      <div class="center-alert-icon" id="centerAlertIcon">ℹ️</div>
      <div class="center-alert-msg" id="centerAlertMsg"></div>
      <div class="center-alert-sub">按回车键 / 点击任意处关闭</div>
    </div>
  </div>

<script>
const state = {
  view: 'gallery',
  category: '同人志（汉化）',
  categories: [],
  page: 1,
  pageSize: 20,
  total: 0,
  keyword: '',
  filter: 'cached',
  items: [],
  selected: new Map(),
  lastClickedIdx: null,
  baseUrl: 'https://www.wnacg.com',
  cacheToken: 0,
};

function showAlert(msg, type = 'info') {
  const mask = document.getElementById('centerAlertMask');
  const box = document.getElementById('centerAlertBox');
  const icon = document.getElementById('centerAlertIcon');
  const text = document.getElementById('centerAlertMsg');
  const iconMap = { info: 'ℹ️', success: '✅', warn: '⚠️', danger: '⛔' };
  box.className = 'center-alert-box ' + (type || 'info');
  icon.textContent = iconMap[type] || 'ℹ️';
  text.textContent = msg;
  mask.classList.add('show');
  clearTimeout(window._alertTimer);
  window._alertTimer = setTimeout(() => mask.classList.remove('show'), type === 'warn' || type === 'danger' ? 2800 : 2000);
}
document.getElementById('centerAlertMask').onclick = () => {
  clearTimeout(window._alertTimer);
  document.getElementById('centerAlertMask').classList.remove('show');
};

async function api(path, opts = {}) {
  const r = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  const data = await r.json();
  if (!r.ok || data.error) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}

function fmtSize(b) {
  if (!b) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB'];
  let i = 0, v = b;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(i >= 2 ? 1 : 0) + ' ' + u[i];
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

async function loadCategories() {
  const res = await api('/api/categories');
  state.categories = res.categories;
  if (!state.categories.some(c => c.name === state.category)) {
    const nonEmpty = state.categories.find(c => c.total > 0);
    state.category = nonEmpty ? nonEmpty.name : state.categories[0].name;
  }
  renderCategories();
}

function setActiveFilter(f) {
  state.filter = f;
  document.querySelectorAll('#filterGroup .seg-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.filter === f);
  });
}

function renderCategories() {
  const wrap = document.getElementById('categoryList');
  wrap.innerHTML = state.categories.map(c => `
    <div class="nav-item ${c.name === state.category ? 'active' : ''}" data-cat="${esc(c.name)}">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(c.name)}</span>
      <span style="display:flex;gap:5px;align-items:center;">
        ${c.cached > 0 ? `<span class="pill pill-amber" title="temp 已缓存封面数">缓${c.cached}</span>` : ''}
        <span class="pill" title="数据库总条数">${c.total}</span>
      </span>
    </div>
  `).join('');
  wrap.querySelectorAll('.nav-item').forEach(el => {
    el.onclick = () => {
      state.category = el.dataset.cat;
      state.page = 1;
      state.selected.clear();
      state.lastClickedIdx = null;
      const catObj = state.categories.find(c => c.name === state.category);
      // 有 temp 缓存时默认看「未下载」(已缓存未下载)，无缓存时自动切「未缓存」以触发缓存
      setActiveFilter(catObj && catObj.cached > 0 ? 'undownloaded' : 'uncached');
      updateBatchBar();
      renderCategories();
      document.getElementById('syncCatName').textContent = state.category;
      if (state.view === 'gallery') loadGallery();
    };
  });
  document.getElementById('syncCatName').textContent = state.category;
}

function switchView(view) {
  state.view = view;
  document.querySelectorAll('.sidebar .nav-item[data-view]').forEach(el => {
    el.classList.toggle('active', el.dataset.view === view);
  });
  ['gallery', 'sync', 'tasks', 'settings', 'guide'].forEach(v => {
    document.getElementById('view-' + v).style.display = v === view ? '' : 'none';
  });
  const titles = { gallery: '封面筛选', sync: '数据库同步', tasks: '下载队列', settings: '网络与设置', guide: '使用说明' };
  document.getElementById('topTitle').textContent = titles[view];
  document.getElementById('searchWrap').style.display = view === 'gallery' ? 'flex' : 'none';
  if (view === 'gallery') loadGallery();
  if (view === 'settings') loadConfig();
  if (view === 'tasks' || view === 'sync') pollStatus();
}

function renderCards() {
  const grid = document.getElementById('galleryGrid');
  if (!state.items.length) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1;">当前条件下暂无条目（若刚清空数据库，请先到左侧「数据库同步」抓取列表）</div>';
    return;
  }
  grid.innerHTML = state.items.map((it, idx) => {
    const sel = state.selected.has(it.box_link);
    const canDelete = it.cached && !it.zip_flag;
    const canRecache = !it.cached && !it.zip_flag;
    const coverSrc = `/api/cover?category=${encodeURIComponent(state.category)}&box_link=${encodeURIComponent(it.box_link || '')}&title=${encodeURIComponent(it.title || '')}&url=${encodeURIComponent(it.cover_link || '')}&v=${it.cached ? 1 : 0}`;
    const fullUrl = (it.box_link || '').startsWith('http') ? it.box_link : (state.baseUrl + (it.box_link || ''));
    let badgesHtml = '';
    if (it.manual && !it.zip_flag) badgesHtml += '<span class="badge badge-manual">需手动</span>';
    if (it.zip_flag) badgesHtml += '<span class="badge badge-zip">已下载</span>';
    else if (it.cached) badgesHtml += '<span class="badge badge-cached">已缓存</span>';
    else if (it.cover_flag) badgesHtml += '<span class="badge badge-removed">已删缓存</span>';
    else badgesHtml += '<span class="badge badge-uncached">未缓存</span>';

    const delTitle = it.zip_flag ? '已下载项目禁止删除' : (!it.cached ? '未缓存封面禁止删除' : '仅删除 temp 封面缓存，不删数据库');
    const recacheTitle = it.zip_flag ? '已下载项目无需缓存' : (it.cached ? '封面已在 temp 中缓存' : '重新下载封面到 temp（误删恢复）');
    return `
      <div class="card ${sel ? 'selected' : ''} ${it._softDeleted ? 'deleted-soft' : ''}" data-idx="${idx}">
        <div class="cover-box" onclick="handleCardClick(event, ${idx})">
          <div class="card-check">${sel ? '✓' : ''}</div>
          <div class="badges">${badgesHtml}</div>
          <img loading="lazy" src="${coverSrc}" alt="" onerror="this.style.opacity=0.15" />
        </div>
        <div class="card-body">
          <div class="card-title" title="${esc(it.title)}">${esc(it.title)}</div>
          <div class="card-actions">
            <button class="btn btn-danger btn-sm" ${canDelete ? '' : 'disabled'} title="${delTitle}" onclick="deleteOne(${idx})">删缓存</button>
            <button class="btn btn-warn btn-sm" ${canRecache ? '' : 'disabled'} title="${recacheTitle}" onclick="cacheOne(${idx})">下载缓存</button>
            <button class="btn ${it.zip_flag ? '' : 'btn-primary'} btn-sm" onclick="downloadOne(${idx})">${it.zip_flag ? '已下载' : '下载 ZIP'}</button>
            <a class="btn btn-sm" href="${esc(fullUrl)}" target="_blank" style="text-decoration:none;">原网址</a>
          </div>
        </div>
      </div>
    `;
  }).join('');
}

async function loadGallery() {
  const token = ++state.cacheToken;
  const q = new URLSearchParams({
    category: state.category,
    page: state.page,
    page_size: state.pageSize,
    keyword: state.keyword,
    filter: state.filter,
  });
  const grid = document.getElementById('galleryGrid');
  grid.innerHTML = '<div class="empty" style="grid-column:1/-1;">加载中...</div>';
  document.getElementById('cacheBanner').classList.remove('show');
  try {
    const res = await api('/api/items?' + q.toString());
    if (token !== state.cacheToken) return;
    state.items = res.items;
    state.total = res.total;
    state.lastClickedIdx = null;
    document.getElementById('resultStats').textContent = `${state.category} · 共 ${res.total} 条（每页 ${state.pageSize} 条）`;
    renderCards();
    renderPager();

    // 在「未缓存」视图下，自动并发缓存当前页封面到 temp 并回填 cover_flag
    if (state.filter === 'uncached') {
      const toCache = state.items.filter(it => !it.cached && !it.zip_flag);
      if (toCache.length > 0) {
        autoCacheCurrentPage(toCache, token);
      }
    }
  } catch (e) {
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1;color:#f87171;">加载失败：${esc(e.message)}</div>`;
  }
}

async function autoCacheCurrentPage(toCache, token) {
  const banner = document.getElementById('cacheBanner');
  const text = document.getElementById('cacheBannerText');
  banner.classList.add('show');
  text.textContent = `正在自动缓存本页 ${toCache.length} 张封面图到 ${state.category}/temp 并回填标记...`;
  try {
    const res = await api('/api/cache_page', {
      method: 'POST',
      body: JSON.stringify({ category: state.category, items: toCache }),
    });
    if (token !== state.cacheToken) return;
    const okSet = new Set(res.cached_links || []);
    state.items.forEach(it => {
      if (okSet.has(it.box_link)) {
        it.cached = true;
        it.cover_flag = true;
        it._softDeleted = false;
      }
    });
    renderCards();
    loadCategories();
    text.textContent = `已自动缓存本页 ${okSet.size} 张封面到 temp 目录，并回填数据库标记`;
    setTimeout(() => { if (token === state.cacheToken) banner.classList.remove('show'); }, 2200);
  } catch (e) {
    if (token === state.cacheToken) {
      text.textContent = '自动缓存部分失败：' + e.message;
    }
  }
}

function renderPager() {
  const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
  const p = document.getElementById('pager');
  p.innerHTML = `
    <button class="btn btn-sm" ${state.page <= 1 ? 'disabled' : ''} onclick="goPage(${state.page - 1})">上一页</button>
    <span style="font-size:15px;color:var(--text-muted);font-weight:600;">第 ${state.page} / ${totalPages} 页</span>
    <button class="btn btn-sm" ${state.page >= totalPages ? 'disabled' : ''} onclick="goPage(${state.page + 1})">下一页</button>
  `;
}

function goPage(n) {
  state.page = Math.max(1, n);
  state.selected.clear();
  updateBatchBar();
  loadGallery();
  document.querySelector('.content').scrollTop = 0;
}

function handleCardClick(ev, idx) {
  const it = state.items[idx];
  if (!it) return;
  if (ev.shiftKey && state.lastClickedIdx !== null) {
    const start = Math.min(state.lastClickedIdx, idx);
    const end = Math.max(state.lastClickedIdx, idx);
    for (let i = start; i <= end; i++) {
      const target = state.items[i];
      if (target) state.selected.set(target.box_link, target);
    }
    renderCards();
  } else {
    if (state.selected.has(it.box_link)) state.selected.delete(it.box_link);
    else state.selected.set(it.box_link, it);
    state.lastClickedIdx = idx;
    const card = document.querySelector(`.card[data-idx="${idx}"]`);
    if (card) {
      const sel = state.selected.has(it.box_link);
      card.classList.toggle('selected', sel);
      card.querySelector('.card-check').textContent = sel ? '✓' : '';
    }
  }
  updateBatchBar();
}

function updateBatchBar() {
  const n = state.selected.size;
  document.getElementById('batchCount').textContent = `已选 ${n} 项`;
  document.getElementById('batchBar').classList.toggle('show', n > 0);
}

async function deleteOne(idx) {
  const it = state.items[idx];
  if (!it) return;
  if (it.zip_flag) { showAlert('已下载项目禁止删除缓存', 'warn'); return; }
  if (!it.cached) { showAlert('未缓存封面禁止删除', 'warn'); return; }
  await performDelete([it]);
}

async function performDelete(items) {
  const deletable = items.filter(it => it.cached && !it.zip_flag);
  const blocked = items.length - deletable.length;
  if (!deletable.length) {
    showAlert('未缓存封面或已下载项目禁止删除', 'warn');
    return;
  }
  try {
    const res = await api('/api/delete_covers', {
      method: 'POST',
      body: JSON.stringify({ category: state.category, items: deletable }),
    });
    const delSet = new Set(res.deleted_links || []);
    delSet.forEach(link => state.selected.delete(link));
    // 保留卡片在当前页并标记为「已删缓存」，方便误删时立即点「下载缓存」恢复！
    state.items.forEach(it => {
      if (delSet.has(it.box_link)) {
        it.cached = false;
        it.cover_flag = true;
        it._softDeleted = true;
      }
    });
    renderCards();
    updateBatchBar();
    loadCategories();
    const skipTotal = blocked + (res.skipped || 0);
    showAlert(
      skipTotal > 0
        ? `已删除 ${delSet.size} 张缓存封面（跳过 ${skipTotal} 个禁止删除项），误删可点「下载缓存」恢复`
        : `已删除 ${delSet.size} 张缓存封面（误删可点「下载缓存」恢复）`,
      'success'
    );
  } catch (e) {
    showAlert('删除失败：' + e.message, 'danger');
  }
}

async function cacheOne(idx) {
  const it = state.items[idx];
  if (!it) return;
  if (it.zip_flag) { showAlert('已下载项目无需重新缓存封面', 'warn'); return; }
  if (it.cached) { showAlert('封面已在 temp 中缓存', 'info'); return; }
  await performCache([it]);
}

async function performCache(items) {
  const targets = items.filter(it => !it.cached && !it.zip_flag);
  if (!targets.length) {
    showAlert('选中项目均已缓存或已下载，无需重复缓存', 'warn');
    return;
  }
  try {
    const res = await api('/api/cache_page', {
      method: 'POST',
      body: JSON.stringify({ category: state.category, items: targets, force: true }),
    });
    const okSet = new Set(res.cached_links || []);
    state.items.forEach(it => {
      if (okSet.has(it.box_link)) {
        it.cached = true;
        it.cover_flag = true;
        it._softDeleted = false;
      }
    });
    renderCards();
    loadCategories();
    showAlert(`已重新下载缓存 ${okSet.size} 张封面到 temp`, 'success');
  } catch (e) {
    showAlert('下载缓存失败：' + e.message, 'danger');
  }
}

async function downloadOne(idx) {
  const it = state.items[idx];
  if (!it) return;
  if (it.zip_flag) {
    showAlert('请勿重复下载', 'warn');
    return;
  }
  try {
    const res = await api('/api/download', {
      method: 'POST',
      body: JSON.stringify({ category: state.category, items: [it] }),
    });
    if (res.queued === 0 && res.duplicates > 0) {
      showAlert('请勿重复下载', 'warn');
    } else {
      showAlert('已加入 ZIP 下载队列', 'success');
    }
    pollStatus();
  } catch (e) { showAlert(e.message, 'warn'); }
}

async function loadConfig() {
  const cfg = await api('/api/config');
  state.baseUrl = (cfg.base_url || 'https://www.wnacg.com').replace(/\/$/, '');
  document.getElementById('cfgBaseUrl').value = cfg.base_url || '';
  document.getElementById('cfgSaveRoot').value = cfg.save_root || '';
  document.getElementById('cfgProxyUrl').value = cfg.proxy_url || '';
  document.getElementById('cfgProxyEnabled').value = String(!!cfg.proxy_enabled);
}

async function pollStatus() {
  try {
    const res = await api('/api/status');
    const sy = res.sync;
    document.getElementById('syncPill').textContent = sy.running ? '运行中' : '空闲';
    document.getElementById('syncMsg').textContent = sy.message || '空闲';
    const pct = sy.total_pages > 0 ? Math.min(100, Math.round(100 * sy.current_page / sy.total_pages)) : (sy.running ? 5 : 0);
    document.getElementById('syncPct').textContent = pct + '%';
    document.getElementById('syncBar').style.width = pct + '%';
    document.getElementById('startSyncBtn').disabled = sy.running;
    document.getElementById('stopSyncBtn').disabled = !sy.running;

    const tasks = res.tasks || [];
    const activeCnt = tasks.filter(t => ['queued', 'resolving', 'downloading'].includes(t.status)).length;
    document.getElementById('taskPill').textContent = activeCnt || tasks.length;

    const tl = document.getElementById('taskList');
    if (!tasks.length) {
      tl.innerHTML = '<div class="empty" style="padding:36px;">暂无下载任务</div>';
    } else {
      const labelMap = { queued: '等待中', resolving: '解析直链', downloading: '下载中', done: '已完成', error: '失败' };
      tl.innerHTML = tasks.map(t => `
        <div class="task-item">
          <div class="task-head">
            <div class="task-title" title="${esc(t.title)}">[${esc(t.category)}] ${esc(t.title)}</div>
            <span class="status-dot st-${t.status}">${labelMap[t.status] || t.status}</span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${(t.progress||0).toFixed(1)}%"></div></div>
          <div class="task-meta">
            <span>进度：${(t.progress||0).toFixed(1)}%</span>
            <span>大小：${fmtSize(t.downloaded)} / ${fmtSize(t.total)}</span>
            ${t.speed > 0 ? `<span>速度：${fmtSize(t.speed)}/s</span>` : ''}
            ${t.error ? `<span style="color:#f87171;">错误：${esc(t.error)}</span>` : ''}
          </div>
        </div>
      `).join('');
    }

    const logHtml = (res.logs || []).slice().reverse().map(l =>
      `<div class="log-${l.level}">[${l.time}] ${esc(l.msg)}</div>`
    ).join('') || '<div style="color:#64748b;">暂无日志</div>';
    document.getElementById('syncLogs').innerHTML = logHtml;
    document.getElementById('taskLogs').innerHTML = logHtml;
  } catch (_) {}
}

// Event bindings
document.querySelectorAll('.sidebar .nav-item[data-view]').forEach(el => {
  el.onclick = () => switchView(el.dataset.view);
});
document.getElementById('themeBtn').onclick = () => {
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
};
document.getElementById('searchBtn').onclick = () => {
  state.keyword = document.getElementById('searchInput').value.trim();
  state.page = 1;
  loadGallery();
};
document.getElementById('searchInput').addEventListener('keydown', e => {
  if (e.key === 'Enter') document.getElementById('searchBtn').click();
});
document.querySelectorAll('#filterGroup .seg-btn').forEach(btn => {
  btn.onclick = () => {
    setActiveFilter(btn.dataset.filter);
    state.page = 1;
    state.selected.clear();
    updateBatchBar();
    loadGallery();
  };
});

document.getElementById('selectDeletableBtn').onclick = () => {
  state.items.forEach(it => {
    if (it.cached && !it.zip_flag) state.selected.set(it.box_link, it);
  });
  renderCards();
  updateBatchBar();
};
document.getElementById('invertSelectBtn').onclick = () => {
  state.items.forEach(it => {
    if (state.selected.has(it.box_link)) state.selected.delete(it.box_link);
    else state.selected.set(it.box_link, it);
  });
  renderCards();
  updateBatchBar();
};
document.getElementById('clearSelectBtn').onclick = () => {
  state.selected.clear();
  renderCards();
  updateBatchBar();
};
document.getElementById('batchClearBtn').onclick = () => {
  state.selected.clear();
  renderCards();
  updateBatchBar();
};
document.getElementById('batchDeleteBtn').onclick = () => {
  performDelete(Array.from(state.selected.values()));
};
document.getElementById('batchCacheBtn').onclick = () => {
  performCache(Array.from(state.selected.values()));
};
document.getElementById('batchDownloadBtn').onclick = async () => {
  const items = Array.from(state.selected.values());
  if (!items.length) return;
  try {
    const res = await api('/api/download', { method: 'POST', body: JSON.stringify({ category: state.category, items }) });
    if (res.queued === 0 && res.duplicates > 0) {
      showAlert('请勿重复下载', 'warn');
    } else if (res.duplicates > 0) {
      showAlert(`已加入 ${res.queued} 本，跳过 ${res.duplicates} 本（请勿重复下载）`, 'warn');
    } else {
      showAlert(`已将 ${res.queued} 本加入下载队列`, 'success');
    }
    state.selected.clear();
    renderCards();
    updateBatchBar();
    pollStatus();
  } catch (e) { showAlert(e.message, 'warn'); }
};

async function scanAndDownloadTemp() {
  try {
    const res = await api('/api/scan_temp', { method: 'POST', body: JSON.stringify({ category: state.category }) });
    if (res.queued === 0 && res.duplicates > 0) {
      showAlert('请勿重复下载（temp 中封面对应 ZIP 均已下载或在队列中）', 'warn');
    } else if (res.queued === 0) {
      showAlert('当前分类 temp 目录中没有待下载的封面', 'warn');
    } else if (res.duplicates > 0) {
      showAlert(`已将 ${res.queued} 个剩余封面加入下载队列，跳过 ${res.duplicates} 个重复项（请勿重复下载）`, 'warn');
    } else {
      showAlert(`已将 temp 中 ${res.queued} 个剩余封面加入 ZIP 下载队列`, 'success');
    }
    pollStatus();
  } catch (e) { showAlert(e.message, 'warn'); }
}
document.getElementById('downloadAllTempBtn').onclick = scanAndDownloadTemp;
document.getElementById('scanTempBtn').onclick = scanAndDownloadTemp;

document.getElementById('startSyncBtn').onclick = async () => {
  try {
    await api('/api/sync/start', {
      method: 'POST',
      body: JSON.stringify({
        category: state.category,
        mode: document.getElementById('syncMode').value,
        start_page: parseInt(document.getElementById('syncStart').value || '1', 10),
        end_page: document.getElementById('syncEnd').value ? parseInt(document.getElementById('syncEnd').value, 10) : null,
      }),
    });
    showAlert('已启动数据库同步', 'success');
    pollStatus();
  } catch (e) { showAlert('启动失败：' + e.message, 'danger'); }
};
document.getElementById('stopSyncBtn').onclick = async () => {
  await api('/api/sync/stop', { method: 'POST', body: '{}' });
  showAlert('已发送停止信号', 'warn');
};
document.getElementById('clearDoneBtn').onclick = async () => {
  await api('/api/tasks/clear', { method: 'POST', body: '{}' });
  pollStatus();
};
document.getElementById('saveCfgBtn').onclick = async () => {
  try {
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({
        base_url: document.getElementById('cfgBaseUrl').value.trim(),
        save_root: document.getElementById('cfgSaveRoot').value.trim(),
        proxy_url: document.getElementById('cfgProxyUrl').value.trim(),
        proxy_enabled: document.getElementById('cfgProxyEnabled').value === 'true',
      }),
    });
    showAlert('设置已保存', 'success');
    loadConfig();
    loadCategories();
  } catch (e) { showAlert('保存失败：' + e.message, 'danger'); }
};
document.getElementById('testNetBtn').onclick = async () => {
  const msg = document.getElementById('testNetMsg');
  msg.textContent = '正在测试连通性...';
  try {
    const res = await api('/api/test_connection', { method: 'POST', body: '{}' });
    msg.style.color = '#4ade80';
    msg.textContent = `连接成功！HTTP ${res.status} · 耗时 ${res.ms} ms · 站点最大页数 ${res.max_page}`;
    showAlert(`连接成功（耗时 ${res.ms} ms）`, 'success');
  } catch (e) {
    msg.style.color = '#f87171';
    msg.textContent = '连接失败：' + e.message;
    showAlert('连接失败：' + e.message, 'danger');
  }
};

document.addEventListener('keydown', e => {
  // 警告弹窗显示时，按回车键或 Esc 键直接关闭弹窗
  const mask = document.getElementById('centerAlertMask');
  if (mask.classList.contains('show')) {
    if (e.key === 'Enter' || e.key === 'Escape' || e.key === ' ') {
      e.preventDefault();
      clearTimeout(window._alertTimer);
      mask.classList.remove('show');
    }
    return;
  }
  if (state.view !== 'gallery') return;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
  if (e.key === 'Delete' && state.selected.size > 0) {
    e.preventDefault();
    performDelete(Array.from(state.selected.values()));
  } else if (e.key === 'Escape' && state.selected.size > 0) {
    state.selected.clear();
    renderCards();
    updateBatchBar();
  }
});

(async function init() {
  await loadConfig();
  await loadCategories();
  const catObj = state.categories.find(c => c.name === state.category);
  setActiveFilter(catObj && catObj.cached > 0 ? 'undownloaded' : 'uncached');
  await loadGallery();
  pollStatus();
  setInterval(pollStatus, 1800);
})();
</script>
</body>
</html>
"""


class RequestHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        length = int(self.headers.get('Content-Length', '0'))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode('utf-8'))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == '/' or path == '/index.html':
            body = HTML_PAGE.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == '/api/categories':
            res = []
            with sqlite3.connect(DB_PATH) as conn:
                existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for c in CATEGORIES:
                    name = c['name']
                    if name in existing:
                        total = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                        zips = conn.execute(f'SELECT COUNT(*) FROM "{name}" WHERE zip_flag=1').fetchone()[0]
                    else:
                        total, zips = 0, 0
                    _, _, entries = STATE.scan_temp_covers(name)
                    res.append({
                        'id': c['id'],
                        'name': name,
                        'total': total,
                        'zips': zips,
                        'cached': len(entries),
                    })
            self._send_json({'categories': res})
            return

        if path == '/api/items':
            cat = qs.get('category', [CATEGORIES[0]['name']])[0]
            page = max(1, int(qs.get('page', ['1'])[0]))
            page_size = min(60, max(1, int(qs.get('page_size', ['20'])[0])))
            keyword = qs.get('keyword', [''])[0].strip()
            flt = qs.get('filter', ['cached'])[0]

            if cat not in CATEGORY_BY_NAME:
                self._send_json({'error': '无效分类'}, 400)
                return

            by_box, by_stem, temp_entries = STATE.scan_temp_covers(cat)
            kw_lower = keyword.lower()

            with sqlite3.connect(DB_PATH) as conn:
                ensure_table(conn, cat)

                if flt == 'downloaded':
                    where = ['zip_flag = 1']
                    params = []
                    if keyword:
                        where.append('title LIKE ?')
                        params.append(f'%{keyword}%')
                    w_sql = ' WHERE ' + ' AND '.join(where)
                    total = conn.execute(f'SELECT COUNT(*) FROM "{cat}"{w_sql}', params).fetchone()[0]
                    rows = conn.execute(
                        f'SELECT title, cover_link, box_link, cover_flag, zip_flag FROM "{cat}"{w_sql} '
                        'LIMIT ? OFFSET ?',
                        params + [page_size, (page - 1) * page_size],
                    ).fetchall()
                    items = []
                    for r in rows:
                        cached_fp = STATE.find_cached_cover(cat, r[0], r[2], by_box, by_stem)
                        items.append({
                            'title': r[0],
                            'cover_link': r[1],
                            'box_link': r[2],
                            'cover_flag': bool(r[3]),
                            'zip_flag': True,
                            'manual': False,
                            'cached': cached_fp is not None,
                        })
                    self._send_json({'total': total, 'page': page, 'page_size': page_size, 'items': items})
                    return

                if flt == 'manual':
                    where = ['zip_flag = -1']
                    params = []
                    if keyword:
                        where.append('title LIKE ?')
                        params.append(f'%{keyword}%')
                    w_sql = ' WHERE ' + ' AND '.join(where)
                    total = conn.execute(f'SELECT COUNT(*) FROM "{cat}"{w_sql}', params).fetchone()[0]
                    rows = conn.execute(
                        f'SELECT title, cover_link, box_link, cover_flag, zip_flag FROM "{cat}"{w_sql} '
                        'LIMIT ? OFFSET ?',
                        params + [page_size, (page - 1) * page_size],
                    ).fetchall()
                    items = []
                    for r in rows:
                        cached_fp = STATE.find_cached_cover(cat, r[0], r[2], by_box, by_stem)
                        zflag = os.path.exists(STATE.zip_filepath(cat, r[0]))
                        items.append({
                            'title': r[0],
                            'cover_link': r[1],
                            'box_link': r[2],
                            'cover_flag': bool(r[3]),
                            'zip_flag': zflag,
                            'manual': not zflag,
                            'cached': cached_fp is not None,
                        })
                    self._send_json({'total': total, 'page': page, 'page_size': page_size, 'items': items})
                    return

                if flt in ('cached', 'undownloaded'):
                    # 已缓存：所有 temp 中存在的封面
                    # 未下载：严格为「已缓存且未下载」
                    db_by_box = {}
                    if temp_entries:
                        box_links = [e['box_link'] for e in temp_entries if e['box_link']]
                        for i in range(0, len(box_links), 500):
                            chunk = box_links[i:i + 500]
                            placeholders = ','.join(['?'] * len(chunk))
                            for r in conn.execute(
                                f'SELECT title, cover_link, box_link, cover_flag, zip_flag FROM "{cat}" WHERE box_link IN ({placeholders})',
                                chunk,
                            ).fetchall():
                                db_by_box[r[2]] = r
                    matched = []
                    for e in temp_entries:
                        row = db_by_box.get(e['box_link'])
                        title = row[0] if row else e['stem']
                        if kw_lower and kw_lower not in title.lower():
                            continue
                        raw_z = row[4] if row else None
                        zflag = (raw_z == 1) or os.path.exists(STATE.zip_filepath(cat, title))
                        manual = (raw_z == -1) and (not zflag)
                        if flt == 'undownloaded' and zflag:
                            continue
                        matched.append({
                            'title': title,
                            'cover_link': row[1] if row else '',
                            'box_link': e['box_link'] or (row[2] if row else ''),
                            'cover_flag': True,
                            'zip_flag': zflag,
                            'manual': manual,
                            'cached': True,
                        })
                    total = len(matched)
                    start = (page - 1) * page_size
                    self._send_json({'total': total, 'page': page, 'page_size': page_size, 'items': matched[start:start + page_size]})
                    return

                # 默认回退 uncached：数据库中 cover_flag 为空且不在 temp 中的条目
                where = ['(cover_flag IS NULL OR cover_flag = 0)']
                params = []
                if keyword:
                    where.append('title LIKE ?')
                    params.append(f'%{keyword}%')
                w_sql = ' WHERE ' + ' AND '.join(where)
                rows = conn.execute(
                    f'SELECT title, cover_link, box_link, cover_flag, zip_flag FROM "{cat}"{w_sql}',
                    params,
                ).fetchall()
                uncached_list = []
                for r in rows:
                    if STATE.find_cached_cover(cat, r[0], r[2], by_box, by_stem) is None:
                        zflag = (r[4] == 1) or os.path.exists(STATE.zip_filepath(cat, r[0]))
                        manual = (r[4] == -1) and (not zflag)
                        uncached_list.append({
                            'title': r[0],
                            'cover_link': r[1],
                            'box_link': r[2],
                            'cover_flag': bool(r[3]),
                            'zip_flag': zflag,
                            'manual': manual,
                            'cached': False,
                        })
                total = len(uncached_list)
                start = (page - 1) * page_size
                self._send_json({'total': total, 'page': page, 'page_size': page_size, 'items': uncached_list[start:start + page_size]})
                return

        if path == '/api/cover':
            cat = qs.get('category', [''])[0]
            box_link = qs.get('box_link', [''])[0]
            title = qs.get('title', [''])[0]
            raw_url = qs.get('url', [''])[0]
            try:
                if cat in CATEGORY_BY_NAME:
                    local_fp = STATE.find_cached_cover(cat, title, box_link)
                    if local_fp and os.path.exists(local_fp):
                        with open(local_fp, 'rb') as f:
                            buf = f.read()
                        img_data = buf[:-1024] if len(buf) > 1024 else buf
                        ctype = detect_image_mime(img_data)
                        self.send_response(200)
                        self.send_header('Content-Type', ctype)
                        self.send_header('Cache-Control', 'no-cache')
                        self.send_header('Content-Length', str(len(img_data)))
                        self.end_headers()
                        self.wfile.write(img_data)
                        return

                data, ctype = STATE.fetch_cover_bytes(raw_url)
                if not data:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.send_response(502)
                self.end_headers()
            return

        if path == '/api/status':
            with STATE.lock:
                payload = {
                    'sync': dict(STATE.sync_state),
                    'tasks': [dict(t) for t in STATE.download_tasks[:100]],
                    'logs': list(STATE.logs),
                }
            self._send_json(payload)
            return

        if path == '/api/config':
            self._send_json(STATE.config)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()

            if path == '/api/config':
                for k in DEFAULT_CONFIG:
                    if k in body:
                        STATE.config[k] = body[k]
                save_config(STATE.config)
                STATE.log('已更新网络与路径配置')
                self._send_json({'ok': True})
                return

            if path == '/api/test_connection':
                t0 = time.time()
                session = STATE.make_session()
                url = STATE.category_url(CATEGORIES[0]['name'], 1)
                r = session.get(url, timeout=15)
                r.raise_for_status()
                tree = etree.HTML(r.text)
                pages = tree.xpath('//*[@id="bodywrap"]/div[2]/div[2]/div/a/text()')
                ms = int((time.time() - t0) * 1000)
                self._send_json({'ok': True, 'status': r.status_code, 'ms': ms, 'max_page': pages[-1] if pages else '?'})
                return

            if path == '/api/cache_page':
                cat = body.get('category', '')
                items = body.get('items', [])
                force = bool(body.get('force', False))
                if cat not in CATEGORY_BY_NAME:
                    self._send_json({'error': '无效分类'}, 400)
                    return

                cached_links = []

                def _worker(it):
                    ok = STATE.cache_single_cover(
                        cat,
                        it['title'],
                        it.get('cover_link', ''),
                        it.get('box_link', ''),
                        force=force,
                    )
                    return it.get('box_link', '') if ok else None

                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                    for res in ex.map(_worker, items):
                        if res:
                            cached_links.append(res)

                if cached_links:
                    STATE.log(f'[{cat}] 缓存 {len(cached_links)} 张封面到 temp 并回填 cover_flag', 'success')
                self._send_json({'ok': True, 'cached_links': cached_links})
                return

            if path == '/api/delete_covers':
                cat = body.get('category', '')
                items = body.get('items', [])
                if cat not in CATEGORY_BY_NAME:
                    self._send_json({'error': '无效分类'}, 400)
                    return

                by_box, by_stem, _ = STATE.scan_temp_covers(cat)
                deleted_links = []
                skipped = 0

                with sqlite3.connect(DB_PATH) as conn:
                    ensure_table(conn, cat)
                    for it in items:
                        title = it.get('title', '')
                        box_link = it.get('box_link', '')
                        row = conn.execute(
                            f'SELECT zip_flag FROM "{cat}" WHERE box_link=? OR title=? LIMIT 1',
                            (box_link, title),
                        ).fetchone()
                        # 仅禁止删除已下载(zip_flag==1)；需手动(zip_flag==-1)允许删除封面缓存
                        is_downloaded = (row[0] == 1 if row else False) or os.path.exists(STATE.zip_filepath(cat, title))
                        if is_downloaded:
                            skipped += 1
                            continue
                        fp = STATE.find_cached_cover(cat, title, box_link, by_box, by_stem)
                        if not fp or not os.path.exists(fp):
                            skipped += 1
                            continue
                        os.remove(fp)
                        deleted_links.append(box_link)

                if deleted_links:
                    STATE.log(f'[{cat}] 删除 {len(deleted_links)} 张封面缓存（数据库未改动）', 'warn')
                self._send_json({'ok': True, 'deleted_links': deleted_links, 'skipped': skipped})
                return

            if path == '/api/download':
                cat = body.get('category', '')
                items = body.get('items', [])
                if cat not in CATEGORY_BY_NAME or not items:
                    self._send_json({'error': '参数无效'}, 400)
                    return
                queued = 0
                duplicates = 0
                for it in items:
                    task, err = STATE.enqueue_download(cat, it['title'], it['box_link'])
                    if task:
                        queued += 1
                    else:
                        duplicates += 1
                self._send_json({'ok': True, 'queued': queued, 'duplicates': duplicates})
                return

            if path == '/api/scan_temp':
                cat = body.get('category', '')
                if cat not in CATEGORY_BY_NAME:
                    self._send_json({'error': '无效分类'}, 400)
                    return
                _, _, entries = STATE.scan_temp_covers(cat)
                queued = 0
                duplicates = 0
                with sqlite3.connect(DB_PATH) as conn:
                    ensure_table(conn, cat)
                    for e in entries:
                        if not e['box_link']:
                            continue
                        row = conn.execute(
                            f'SELECT title FROM "{cat}" WHERE box_link=? LIMIT 1',
                            (e['box_link'],),
                        ).fetchone()
                        title = row[0] if row else e['stem']
                        task, err = STATE.enqueue_download(cat, title, e['box_link'], temp_cover_path=e['filepath'])
                        if task:
                            queued += 1
                        else:
                            duplicates += 1
                self._send_json({'ok': True, 'queued': queued, 'duplicates': duplicates})
                return

            if path == '/api/sync/start':
                cat = body.get('category', '')
                if cat not in CATEGORY_BY_NAME:
                    self._send_json({'error': '无效分类'}, 400)
                    return
                STATE.start_sync(
                    cat,
                    mode=body.get('mode', 'incremental'),
                    start_page=body.get('start_page', 1),
                    end_page=body.get('end_page'),
                )
                self._send_json({'ok': True})
                return

            if path == '/api/sync/stop':
                STATE.stop_sync()
                self._send_json({'ok': True})
                return

            if path == '/api/tasks/clear':
                with STATE.lock:
                    STATE.download_tasks = [t for t in STATE.download_tasks if t['status'] not in ('done', 'error')]
                    STATE.download_task_map = {t['id']: t for t in STATE.download_tasks}
                self._send_json({'ok': True})
                return

            self.send_response(404)
            self.end_headers()
        except Exception as e:
            self._send_json({'error': str(e)}, 500)


def find_free_port(preferred=8765):
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(('127.0.0.1', port)) != 0:
                return port
    return 0


def main():
    port = find_free_port(8765)
    server = ThreadingHTTPServer(('127.0.0.1', port), RequestHandler)
    url = f'http://127.0.0.1:{port}'
    print(f'WNACG 封面筛选与下载管理器已启动：{url}')
    print('按 Ctrl+C 停止服务')
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n服务已停止')
        server.server_close()


if __name__ == '__main__':
    main()
