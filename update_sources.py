import re
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

# ================= 1. 上游开源直播源列表（可随时增删） =================
SOURCE_URLS = [
    # 央视/卫视/部分港澳台（含 IPv4 & IPv6）
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u",
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv6.m3u",
    # 港澳台及海外补充源
    "https://epg.pw/test_channels_hong_kong.m3u",
    "https://epg.pw/test_channels_taiwan.m3u",
    "https://epg.pw/test_channels_macau.m3u",
    # 社区聚合源（常含纬来、东森、HBO等）
    "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/ipv6.m3u",
]

# ================= 2. 频道白名单与分组规则 =================
# 格式: "分组名": [(标准频道名, 匹配正则), ...]
CHANNEL_RULES = {
    "央视": [
        ("CCTV-1 综合", r"cctv-?1(?!\d)"),
        ("CCTV-2 财经", r"cctv-?2(?!\d)"),
        ("CCTV-3 综艺", r"cctv-?3(?!\d)"),
        ("CCTV-4 中文国际", r"cctv-?4(?!\d)"),
        ("CCTV-5 体育", r"cctv-?5(?!\d|\+)"),
        ("CCTV-5+ 体育赛事", r"cctv-?5\+"),
        ("CCTV-6 电影", r"cctv-?6(?!\d)"),
        ("CCTV-8 电视剧", r"cctv-?8(?!\d)"),
        ("CCTV-13 新闻", r"cctv-?13"),
    ],
    "卫视": [
        ("湖南卫视", r"湖南卫视"),
        ("浙江卫视", r"浙江卫视"),
        ("江苏卫视", r"江苏卫视"),
        ("东方卫视", r"东方卫视"),
        ("北京卫视", r"北京卫视"),
        ("广东卫视", r"广东卫视"),
        ("深圳卫视", r"深圳卫视"),
    ],
    "港澳台": [
        ("凤凰卫视中文台", r"凤凰.*中文"),
        ("凤凰卫视资讯台", r"凤凰.*资讯"),
        ("凤凰卫视香港台", r"凤凰.*香港"),
        ("翡翠台", r"翡翠台|tvb.*jade"),
        ("明珠台", r"明珠台|tvb.*pearl"),
        ("东森新闻", r"东森新闻|東森新聞"),
        ("东森综合", r"东森综合|東森綜合"),
        ("东森洋片", r"东森洋片|東森洋片"),
        ("东森电影", r"东森电影|東森電影"),
        ("纬来体育", r"纬来体育|緯來體育"),
        ("纬来日本", r"纬来日本|緯來日本"),
        ("纬来电影", r"纬来电影|緯來電影"),
        ("TVBS新闻", r"tvbs.*新闻|tvbs.*新聞"),
        ("中天新闻", r"中天新闻|中天新聞"),
    ],
    "影视与海外": [
        ("HBO 亚洲/台湾", r"\bhbo\b(?!.*hits|.*family|.*signature)"),
        ("HBO Hits", r"hbo.*hits|hbo强档"),
        ("HBO Family", r"hbo.*family|hbo温馨"),
        ("Cinemax", r"cinemax"),
        ("Star Movies", r"star\s*movies|卫视西片"),
    ],
}

# 每个频道最多保留几条最快的备用线路
MAX_URLS_PER_CHANNEL = 5
# 测速超时时间（秒）
TIMEOUT = 4
# 并发线程数
MAX_WORKERS = 30
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def fetch_and_parse(url):
    """拉取并解析 M3U 或 TXT 格式的直播源"""
    channels = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.encoding = "utf-8"
        lines = resp.text.splitlines()
    except Exception as e:
        print(f"[拉取失败] {url}: {e}")
        return channels

    current_name = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        # 解析 M3U 格式
        if line.startswith("#EXTINF"):
            parts = line.split(",")
            current_name = parts[-1].strip() if len(parts) > 1 else ""
        elif line.startswith("http"):
            if current_name:
                channels.append((current_name, line))
                current_name = None
        # 兼容 TXT 格式 (频道名,http://...)
        elif "," in line and "http" in line:
            name, stream_url = line.split(",", 1)
            channels.append((name.strip(), stream_url.strip()))
    return channels


def match_channel(raw_name):
    """按规则匹配并标准化频道名"""
    clean_name = raw_name.lower().replace(" ", "")
    for group, rules in CHANNEL_RULES.items():
        for std_name, pattern in rules:
            if re.search(pattern, clean_name, re.IGNORECASE):
                return group, std_name
    return None, None


def test_stream(group, std_name, url):
    """测试流媒体连通性与响应延迟"""
    start = time.time()
    try:
        # 使用 stream=True 只拉取头部和少量数据，不下载完整视频流
        with requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True) as r:
            if r.status_code == 200:
                # 尝试读取前 1024 字节确认有实际数据流
                chunk = next(r.iter_content(chunk_size=1024), None)
                if chunk:
                    latency = round((time.time() - start) * 1000)
                    return (group, std_name, url, latency)
    except Exception:
        pass
    return None


def main():
    print("1. 开始拉取上游直播源...")
    candidates = set()
    for src in SOURCE_URLS:
        items = fetch_and_parse(src)
        for raw_name, stream_url in items:
            group, std_name = match_channel(raw_name)
            if group and std_name:
                candidates.add((group, std_name, stream_url))

    print(f"2. 筛选出符合白名单的候选线路共 {len(candidates)} 条，开始并发测速...")
    valid_channels = defaultdict(list)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(test_stream, g, n, u) for g, n, u in candidates
        ]
        for future in as_completed(futures):
            res = future.result()
            if res:
                group, std_name, url, latency = res
                valid_channels[(group, std_name)].append((latency, url))

    print("3. 正在生成 my_tv.m3u 文件...")
    # 写入 M3U 头部并挂载开源 EPG 电子节目单
    m3u_lines = ['#EXTM3U x-tvg-url="https://epg.51zmt.top:8001/e.xml"']

    for group, rules in CHANNEL_RULES.items():
        for std_name, _ in rules:
            urls = valid_channels.get((group, std_name), [])
            if not urls:
                continue
            # 按延迟从低到高排序，取前 N 条
            urls.sort(key=lambda x: x[0])
            for latency, url in urls[:MAX_URLS_PER_CHANNEL]:
                m3u_lines.append(
                    f'#EXTINF:-1 tvg-name="{std_name}" group-title="{group}",{std_name}'
                )
                m3u_lines.append(url)

    with open("my_tv.m3u", "w", encoding="utf-8") as f:
        f.write("\n".join(m3u_lines) + "\n")

    print(f"完成！共生成有效频道 {len(valid_channels)} 个。")


if __name__ == "__main__":
    main()
