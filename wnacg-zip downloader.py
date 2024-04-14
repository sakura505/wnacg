from codecs import encode, decode
import requests
from lxml import etree
import os
import sqlite3


# 创建各分类的url类
def url_select():
    n = input(
        "请选择类型：\n1.同人志（汉化）；\n2.3D漫画；\n3.cosplay；\n4.单行本（汉化）；\n5.韩漫（汉化）；\n6.画集（用于查询缺失漫画）；\n请输入:")
    while True:
        if n == '1':
            typ = '同人志（汉化）'
            url = 'https://wnacg.com/albums-index-cate-1.html'
            break
        elif n == '2':
            typ = 'CG漫画'
            url = 'https://wnacg.com/albums-index-cate-22.html'
            break
        elif n == '3':
            typ = 'cosplay'
            url = 'https://wnacg.com/albums-index-cate-3.html'
            break
        elif n == '4':
            typ = '单行本（汉化）'
            url = 'https://wnacg.com/albums-index-cate-9.html'
            break
        elif n == '5':
            typ = '韩漫（汉化）'
            url = 'https://wnacg.com/albums-index-cate-20.html'
        elif n == '6':
            typ = 'CG画集'
            url = 'https://wnacg.com/albums-index-cate-2.html'
            break
        else:
            n = input('请重新输入:')
    return typ, url


# 用于得到搜索内容的最大页面值
def page_max(url):
    # 实例化首页etree
    tree = etree.HTML(requests.get(url=url, headers=header, proxies=proxies).text)
    # 获得页面数最大值，并且出现超出list取值范围的情况为搜索无结果则退出程序
    try:
        p = tree.xpath('//*[@id="bodywrap"]/div[2]/div[2]/div/a/text()')[-1]  # 根据网站的页面布局，取得后的list最后一个就是最大值
    except IndexError:
        print('搜索无结果，请重新开始')
        exit()
    return p


# 将首页url进行对应页数url转换
def page_select(url, page):
    new_url = url[:30] + '-page-' + str(page) + url[30:]
    return new_url


# 将搜索时候得到的名称中的不规范字符去掉
def em(n):
    n = n.replace('<em>', '')
    n = n.replace('</em>', '')
    n = n.replace('/', '')
    n = n.replace(':', '')
    n = n.replace('*', '')
    n = n.replace('"', '')
    n = n.replace('<', '')
    n = n.replace('>', '')
    n = n.replace('|', '')
    n = n.replace('？', '')
    n = n.replace('\\', '')
    n = n.replace('\\xa0\\xa0', '')
    n = n.replace('?', '')
    return n


# 图片文件的下载函数，并保存到wnacg/temp文件夹。
def pic_download(filepath, url):
    url = 'https:' + url
    while url:
        try:
            img_data = requests.get(url=url, headers=header, proxies=proxies).content
            with open(filepath, "wb") as f:
                f.write(img_data)
                print(os.path.basename(filepath) + '下载完毕')
            break
        except:
            print("连接超时，请重试")


# 取得zip文件的下载链接
def get_zip_link(b_link):
    b_link = 'https://wnacg.com' + b_link
    while b_link:
        try:
            box_page_tree = etree.HTML(requests.get(url=b_link, headers=header, proxies=proxies).text)
            zp = box_page_tree.xpath('//*[@id="ads"]/a/@href')
            zp = 'https://wnacg.com' + zp[0]
            # 以上得到下载zip的页面地址
            download_page_tree = etree.HTML(requests.get(url=zp, headers=header, proxies=proxies).text)
            zip_lnk = download_page_tree.xpath('//*[@id="adsbox"]/a[1]/@href')
            zip_lnk = 'https:' + zip_lnk[0]
            print(zip_lnk)
            # 以上得到zip的下载地址
            return zip_lnk
        except Exception as e:
            print(f"发生错误：{e}，将重新尝试下载")


def download_zip(zip_lnk, nam, typ):
    while zip_lnk:
        try:
            response = requests.get(zip_lnk, stream=True, headers=header, proxies=proxies, timeout=60)
            total_size = int(response.headers.get('content-length', 0))
            block_size = 1048576  # 1 MB 之前使用1kb经常是速度很慢
            progress = 0
            filepath = f'F:/wnacg/{typ}/{em(nam)}.zip'
            with open(filepath, 'wb') as f:
                for data in response.iter_content(block_size):
                    progress += len(data)
                    f.write(data)
                    done = int(50 * progress / total_size)
                    print("\r[%s%s]" % ('=' * done, ' ' * (50 - done)), end='')
            if progress == total_size:
                break
            else:
                print('文件下载不完整，将重新下载')
        except Exception as e:
            print(f"发生错误：{e}，将重新尝试下载")


# 以下是用来写入，读取及更新库的函数
def database_write_box(t_list, c_list, b_list, typ):
    conn = sqlite3.connect('wnacg-box.db')  # 文件不存在，那么它会被自动创建
    # 链接数据库
    cur = conn.cursor()
    # 建立数据库游标
    cur.execute(f'CREATE TABLE IF NOT EXISTS {typ} (title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, '
                'cover_flag INTEGER,zip_flag INTEGER)')
    # 没有建立这个表格则建立否则跳过
    print('正在写入图集列表数据库')
    for c in zip(t_list, c_list, b_list, ):
        cur.execute(f"INSERT OR IGNORE INTO {typ} (title, cover_link, box_link)  VALUES {c} ")
        # 将多个可迭代对象zip，可获得一个元组，将得到的元组直接放入表格中的一行
    conn.commit()


def database_update_box(t_list, c_list, b_list, typ):
    conn = sqlite3.connect('wnacg-box.db')  # 文件不存在，那么它会被自动创建
    # 链接数据库
    cur = conn.cursor()
    # 建立数据库游标
    cur.execute(f"ALTER TABLE {typ}  RENAME TO temp_table")
    # 将原数据表改名为临时表
    cur.execute(f'CREATE TABLE IF NOT EXISTS {typ} (title TEXT PRIMARY KEY, cover_link TEXT, box_link TEXT, '
                'cover_flag INTEGER,zip_flag INTEGER)')
    # 没有建立这个表格则建立否则跳过
    print('正在写入图集列表数据库')
    for c in zip(t_list, c_list, b_list, ):
        cur.execute(f"INSERT OR IGNORE INTO {typ} (title, cover_link, box_link)  VALUES {c} ")
        # 将多个可迭代对象zip，可获得一个元组，将得到的元组直接放入表格中的一行
    cur.execute(f"INSERT OR IGNORE INTO {typ} (title, cover_link, box_link, cover_flag, zip_flag) "
                f"SELECT title, cover_link, box_link, cover_flag, zip_flag FROM temp_table")
    cur.execute("DROP TABLE temp_table")
    # 将临时表复制到新表后面，如有重复忽略，然后删除临时表
    conn.commit()


# 用来统计数据库指定标签页中共有多少条数据
def database_count(typ):
    conn = sqlite3.connect('wnacg-box.db')
    # 链接数据库
    cur = conn.cursor()
    # 建立数据库游标
    count = cur.execute(f"SELECT COUNT(title) FROM {typ}").fetchone()[0]
    # 没有建立这个表格则建立否则跳过
    return count


def database_load_box(typ):
    conn = sqlite3.connect('wnacg-box.db')
    cur = conn.cursor()
    cur.execute(f"SELECT title,cover_link,box_link FROM {typ} WHERE cover_flag=0 OR cover_flag IS NULL")
    row = cur.fetchone()
    return row


def database_update(typ, name, flag):
    conn = sqlite3.connect('wnacg-box.db')
    cur = conn.cursor()
    name = name.replace("\'", "\'\'")
    # 此处将单引号换成两个单引号，防止因单引号问题引发的标记错误，写入的时候不需要是因为数据是作为元组写入的不存在语句中的单引号问题
    cur.execute(f"UPDATE {typ} SET {flag}=1 WHERE title='{name}'")
    conn.commit()
    print(f"将{name}{flag}设置为1")


def database_index(table, key):
    conn = sqlite3.connect('wnacg-box.db')
    cur = conn.cursor()
    key = key.replace("\'", "\'\'")
    # 替换掉关键字中带者的单引号，防止sql语句认错
    cur.execute(f"SELECT title,cover_link,box_link FROM {table} WHERE title LIKE '%{key}%' AND cover_flag IS NULL")
    row = cur.fetchone()
    return row


# 用来跟图片文件末尾添加字符的函数，先转化为bytes写入，注意要用UTF-8
def add_info(container_file, data):
    f = open(container_file, "ab")
    data = encode(data, encoding='utf-8')
    if len(data) <= 1024:
        data = data + encode(' ', encoding='utf-8') * (1024 - len(data))  # 这里给末尾添加空格，空格也要转为bytes，凑够1024字节
    else:
        raise Exception("flag data too long")
    f.write(data)
    f.close()


# 用来跟图片文件末尾添加字符的函数，读取bytes后取后1024位转为str然后去掉末尾添加的空格，注意要用UTF-8
def read_info(path):
    f = open(path, "rb")
    container = f.read()
    box_link = decode(container[len(container) - 1024:len(container)], encoding="utf-8").rstrip()
    print(box_link)
    print(f'已解析{os.path.basename(path)}地址')
    f.close()
    return box_link


if __name__ == '__main__':
    proxies = {'http': 'http://127.0.0.1:7890',
               'https': 'http://127.0.0.1:7890'}
    header = {
        'User-Agent': 'Mozilla/5.0(WindowsNT10.0;Win64;x64)AppleWebKit/537.36(KHTML,'
                      'likeGecko)Chrome/100.0.4896.127Safari/537.36Edg/100.0.1185.44'
    }
    # 检测文件夹没有则创建
    if not os.path.exists('F:/wnacg'):
        os.mkdir('F:/wnacg')
    # 选择功能
    while True:
        func = input(
            "请选择功能：\n1.新建图集数据库；\n2.更新图集数据库\n3.下载连续封面图并将链接写入图片\n4.下载指定封面图并将链接写入图片\n5.解析封面图地址并下载同时清空封面图\n请输入序号:")
        if func == '1':
            typ_url = url_select()
            p_max = int(page_max(typ_url[1]))
            print(f"本次结果共{p_max}页,每页20本")
            input('请按回车开始下一步...')
            page_min = 1
            while True:
                try:
                    # 开始按照需要下载的page数进行循环
                    for p in range(page_min, p_max + 1):
                        # 将首页的url和当前的页数p作为参数传入函数得到所需页数的url，并且etree化
                        page_tree = etree.HTML(requests.get(url=page_select(typ_url[1], p), headers=header,
                                                            proxies=proxies).text)
                        # 封面图片名称列表
                        cover_title_list = page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@title')
                        # 封面图片下载链接列表
                        cover_link_list = page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div/a/img/@src')
                        # 封面图片对应详情页面
                        box_link_list = page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@href')
                        # 开始循环get请求，用zip()函数将两个列表用for循环并列输出，这样可以将名字与文件一一对应
                        database_write_box(cover_title_list, cover_link_list, box_link_list, typ_url[0])
                        # 以上这部分完成封面图片下载并命名
                        print(f'第{p}页信息记录完毕，共{p_max}页')
                    break
                # 出错后记录出错时候的循环值并重新定义循环范围，以达到继续下载的目的
                except Exception as e:
                    print(f"发生错误：{e}，将从断开处继续获取数据")
                    page_min = p

        elif func == '2':
            typ_url = url_select()
            p_max = int(page_max(typ_url[1]))
            page_update = p_max - int(database_count(typ_url[0])) // 20
            # 这里减7是因为这些图集有重名，多达7页至少，可以更换主键以保证数量，但同名估计也没有什么好看的，故减去，以后同名的增加很多依然要手动
            print(f"本次结果共{p_max}页,每页20本，与数据库对比后需要更新{page_update}页")
            input('开始请按回车...')
            cover_title_list = []
            cover_link_list = []
            box_link_list = []
            page_min = 1
            while True:
                try:
                    # 开始按照需要下载的page数进行循环
                    for p in range(page_min, page_update + 1):
                        # 将首页的url和当前的页数p作为参数传入函数得到所需页数的url，并且etree化
                        page_tree = etree.HTML(
                            requests.get(url=page_select(typ_url[1], p), headers=header,
                                         proxies=proxies).text)
                        # 封面图片名称列表
                        cover_title_list.extend(page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@title'))
                        # 封面图片下载链接列表
                        cover_link_list.extend(page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div/a/img/@src'))
                        # 封面图片对应详情页面
                        box_link_list.extend(page_tree.xpath(
                            '//div[@class="grid"]//ul[@class="cc"]/li/div[@class="info"]/div[@class="title"]/a/@href'))
                        print(f'第{p}页信息记录完毕，共{page_update}页')
                    database_update_box(cover_title_list, cover_link_list, box_link_list, typ_url[0])
                    break
                # 出错后记录出错时候的循环值并重新定义循环范围，以达到继续下载的目的
                except Exception as e:
                    print(f"发生错误：{e}，将从断开处继续获取数据")
                    page_min = p

        elif func == '3':
            typ_url = url_select()
            os.makedirs(f'F:/wnacg/{typ_url[0]}/temp', exist_ok=True)
            num = input('请表明本次输出的封面图数量:')
            for _ in range(int(num)):
                title, link, box = database_load_box(typ_url[0])
                path = f'F:/wnacg/{typ_url[0]}/temp/{em(title)}.png'
                pic_download(path, link)
                add_info(path, box)
                # 以上将box地址写入图片末尾1024个字符
                database_update(typ_url[0], title, 'cover_flag')

        elif func == '4':
            typ_url = url_select()
            os.makedirs(f'F:/wnacg/{typ_url[0]}/temp', exist_ok=True)
            key = input('请表明本次输出的封面关键词:')
            while database_index(typ_url[0], key):
                title, link, box = database_index(typ_url[0], key)
                path = f'F:/wnacg/{typ_url[0]}/temp/{em(title)}.png'
                pic_download(path, link)
                add_info(path, box)
                # 以上将box地址写入图片末尾1024个字符
                database_update(typ_url[0], title, 'cover_flag')
            else:
                print('该关键词不存在或者已经输出完毕')

        elif func == '5':
            typ_url = url_select()
            files = os.listdir(f'F:/wnacg/{typ_url[0]}/temp')
            for file in files:
                if '.png' in file:  # 有时候会出现ini文件所以要判断
                    title = file[:len(file) - 4]
                    path = f'F:/wnacg/{typ_url[0]}/temp/{file}'
                    box_link = read_info(path)
                    zip_link = get_zip_link(box_link)
                    download_zip(zip_link, title, typ_url[0])
                    database_update(typ_url[0], title, 'zip_flag')
                    print('zip文件下载完毕，并删除cover')
                    os.remove(path)
                else:
                    continue
