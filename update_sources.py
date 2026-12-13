import re
import time
import urllib3
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

# 禁用 HTTPS 证书警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ================= 1. 扩充后的上游直播源列表 =================
SOURCE_URLS = [
    # 【内地 IPv6 高清主力】（GitHub 无法测速，脚本会自动免测保留）
    "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/ipv6.m3u",
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv6.m3u",
    # 【内地 IPv4 + 综合】
    "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u",
    "https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u",
    # 【港澳台 & 海外影视主力源】
    "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u",
    "https://raw.githubusercontent.com/YueChan/Live/main/IPTV.m3u",
    "https://raw.githubusercontent.com/YanG-1989/m3u/main/Gather.m3u",
    "https://epg.pw/test_channels_hong_kong.m3u",
    "https://epg.pw/test_channels_taiwan.m3u",
]

# ================= 2. 频道白名单与分组规则 =================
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
        ("凤凰卫视中文台", r"凤凰.*中文|鳳凰.*中文"),
        ("凤凰卫视资讯台", r"凤凰.*资讯|鳳凰.*資訊"),
        ("凤凰卫视香港台", r"凤凰.*香港|鳳凰.*香港"),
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
        ("HBO Hits", r"hbo.*hits|hbo强档|hbo強檔"),
        ("HBO Family", r"hbo.*family|hbo温馨|hbo溫馨"),
        ("Cinemax", r"cinemax"),
        ("Star Movies", r"star\s*movies|卫视西片|衛視西片"),
    ],
}

MAX_URLS_PER_CHANNEL = 6   # 每个频道保留最多 6 条线路
TIMEOUT = 6                # 放宽超时到 6 秒
MAX_WORKERS = 30
SKIP_IPV6_TEST = True      # GitHub Actions 必须开启：IPv6 免测直接保留

HEADERS = {
    "User-Agent": "AptvPlayer/1.3.0 (iPhone; iOS 17.0; Scale/3.00)"
}


def is_ipv6(url):
    return "://[" in url


def is_valid_live_url(url):
    """过滤掉明显不是直播流的假链接（如短视频 mp4）"""
    bad_exts = (".mp4", ".jpg", ".png", ".jpeg", ".gif", ".html")
    clean_url = url.split("?")[0].lower()
    return not clean_url.endswith(bad_exts)


def fetch_and_parse(url):
    channels = []
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12, verify=False)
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
        if line.startswith("#EXTINF"):
            parts = line.split(",")
            current_name = parts[-1].strip() if len(parts) > 1 else ""
        elif line.startswith("http"):
            if current_name and is_valid_live_url(line):
                channels.append((current_name, line))
            current_name = None
        elif "," in line and "http" in line:
            name, stream_url = line.split(",", 1)
            stream_url = stream_url.strip()
            if is_valid_live_url(stream_url):
                channels.append((name.strip(), stream_url))
    print(f"[拉取成功] {url} -> 解析到 {len(channels)} 条原始线路")
    return channels


def match_channel(raw_name):
    clean_name = raw_name.lower().replace(" ", "")
    for group, rules in CHANNEL_RULES.items():
        for std_name, pattern in rules:
            if re.search(pattern, clean_name, re.IGNORECASE):
                return group, std_name
    return None, None


def test_stream(group, std_name, url):
    # 如果是 IPv6 且开启了免测，直接赋予 100ms 默认延迟放行
    if SKIP_IPV6_TEST and is_ipv6(url):
        return (group, std_name, url, 100)

    start = time.time()
    try:
        with requests.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True, verify=False) as r:
            if r.status_code in (200, 206, 302):
                chunk = next(r.iter_content(chunk_size=512), None)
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

    print(f"\n2. 命中白名单的候选线路共 {len(candidates)} 条，开始并发测速...")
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

    print("\n3. 正在生成 my_tv.m3u 文件...")
    m3u_lines = ['#EXTM3U x-tvg-url="https://epg.51zmt.top:8001/e.xml"']
    total_streams = 0

    for group, rules in CHANNEL_RULES.items():
        for std_name, _ in rules:
            urls = valid_channels.get((group, std_name), [])
            if not urls:
                continue
            urls.sort(key=lambda x: x[0])
            for latency, url in urls[:MAX_URLS_PER_CHANNEL]:
                m3u_lines.append(
                    f'#EXTINF:-1 tvg-name="{std_name}" group-title="{group}",{std_name}'
                )
                m3u_lines.append(url)
                total_streams += 1

    with open("my_tv.m3u", "w", encoding="utf-8") as f:
        f.write("\n".join(m3u_lines) + "\n")

    print(f"完成！共生成有效频道 {len(valid_channels)} 个，总计 {total_streams} 条线路。")


if __name__ == "__main__":
    main()
