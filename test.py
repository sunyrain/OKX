import requests
import time
import smtplib
from email.mime.text import MIMEText
from email.header import Header
import logging
from typing import List, Dict
from concurrent.futures import ThreadPoolExecutor, as_completed

# ======== 用户配置 ========
SMTP_HOST = 'smtp.qq.com'
SMTP_PORT = 465
SENDER_EMAIL = 'jeffreyq@qq.com'
SENDER_PASSWORD = 'atnmoqssgcwgbabh'
RECEIVER_EMAIL = 'jeffreyq@qq.com'
SCAN_INTERVAL = 60  # 扫描间隔（秒）
PREV_CANDLE_THRESHOLD = 3.0   # 上一根已完成K线涨幅阈值（%）
CURRENT_CANDLE_THRESHOLD = 1.0  # 当前（可能未完成）K线涨幅阈值（%）

# ======== 日志配置 ========
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

SESSION = requests.Session()
BASE = "https://www.okx.com"


def get_usdt_spot_with_24h_volume() -> List[str]:
    """
    只监控 24h 有成交量的 USDT 现货币对：
    通过 /market/tickers?instType=SPOT 获取 vol24h，筛选 instId 以 -USDT 结尾且 vol24h > 0
    """
    url = f"{BASE}/api/v5/market/tickers?instType=SPOT"
    try:
        resp = SESSION.get(url, timeout=10)
        if resp.status_code != 200:
            logging.error(f"获取 tickers 失败: HTTP {resp.status_code}")
            return []
        data = resp.json()
        if data.get('code') != '0':
            logging.error(f"获取 tickers 失败: {data.get('msg')}")
            return []
        tickers = data.get('data', [])
        inst_ids = [
            t['instId'] for t in tickers
            if t.get('instId', '').endswith('-USDT') and float(t.get('vol24h', 0) or 0) > 0
        ]
        logging.info(f"成功获取 {len(inst_ids)} 个 24h有成交量的 USDT 现货交易对")
        return inst_ids
    except Exception as e:
        logging.error(f"请求 tickers 失败: {e}")
        return []


def get_two_latest_5m_candles(instId: str):
    """
    获取单个交易对最近两根5分钟K线：
    返回 [(prev_open, prev_close), (curr_open, curr_close)]
    - 最新一根（curr）可能未完成
    - 上一根（prev）为已完成
    """
    url = f"{BASE}/api/v5/market/candles?instId={instId}&bar=5m&limit=2"
    try:
        resp = SESSION.get(url, timeout=10)
        if resp.status_code != 200:
            logging.warning(f"获取{instId} K线失败: HTTP状态码 {resp.status_code}")
            return None
        data = resp.json()
        if data.get('code') != '0':
            logging.warning(f"获取 {instId} K线失败 - API错误: {data.get('msg')}")
            return None

        rows = data.get('data', [])
        if len(rows) < 2:
            return None

        # OKX 返回按时间倒序：[最新(可能未完成), 上一根(已完成)]
        curr = rows[0]
        prev = rows[1]
        curr_open = float(curr[1]); curr_close = float(curr[4])
        prev_open = float(prev[1]); prev_close = float(prev[4])
        return (prev_open, prev_close), (curr_open, curr_close)
    except requests.exceptions.RequestException as e:
        logging.error(f"获取{instId} K线网络请求失败: {e}")
    except Exception as e:
        logging.error(f"处理{instId} K线数据时发生未知错误: {e}")
    return None


def scan_market():
    instruments = get_usdt_spot_with_24h_volume()
    if not instruments:
        logging.warning("未能获取有效交易对列表，跳过本轮扫描。")
        return []

    hot_coins = []
    logging.info(f"正在分析 {len(instruments)} 个交易对的5分钟涨幅...")

    def fetch_and_check(inst):
        time.sleep(0.2)  # 温和限速，避免触发风控
        candles = get_two_latest_5m_candles(inst)
        if not candles:
            return None

        (prev_open, prev_close), (curr_open, curr_close) = candles
        if prev_open > 0 and curr_open > 0:
            prev_change = ((prev_close - prev_open) / prev_open) * 100
            curr_change = ((curr_close - curr_open) / curr_open) * 100
            logging.info(f"{inst} - 上一根: {prev_change:.2f}%, 当前: {curr_change:.2f}%")

            if prev_change >= PREV_CANDLE_THRESHOLD and curr_change >= CURRENT_CANDLE_THRESHOLD:
                return {
                    'symbol': inst,
                    'prev_change': f"{prev_change:.2f}%",
                    'curr_change': f"{curr_change:.2f}%",
                    'prev_open': prev_open,
                    'prev_close': prev_close,
                    'curr_open': curr_open,
                    'curr_close': curr_close
                }
        return None

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(fetch_and_check, inst) for inst in instruments]
        for future in as_completed(futures):
            res = future.result()
            if res:
                hot_coins.append(res)

    logging.info(f"本轮扫描完成，发现 {len(hot_coins)} 个符合条件的币种")
    return hot_coins


from email.utils import formataddr

def send_email_alert(coins: List[Dict]):
    """发送邮件提醒"""
    if not coins:
        logging.info("没有符合条件的币种，不发送邮件。")
        return

    # --- 邮件正文部分（和原来一样，无需改动） ---
    body = f"<h2>OKX 市场监控提醒</h2>"
    body += f"<p>最近5分钟内，以下币种涨幅超过 {PREV_CANDLE_THRESHOLD}%：</p>"
    body += "<table border='1' cellpadding='5' cellspacing='0' style='border-collapse: collapse;'>"
    body += "<tr style='background-color:#f2f2f2;'><th>交易对</th><th>前五分钟涨幅</th><th>当前涨幅</th></tr>"

    for coin in coins:
        body += f"<tr><td>{coin['symbol']}</td><td>{coin['prev_change']}</td><td>{coin['curr_change']}</td></tr>"

    body += "</table><p style='color: #888; font-size: 12px;'>*自动发送，请勿回复*</p>"

    # --- 邮件头设置（关键改动在这里） ---
    msg = MIMEText(body, 'html', 'utf-8')
    
    # 【旧代码 - 已注释】
    # msg['From'] = Header(f"OKX监控 <{SENDER_EMAIL}>", 'utf-8')
    
    # 【新代码 - 使用 formataddr 保证格式正确】
    msg['From'] = formataddr((Header('OKX监控', 'utf-8').encode(), SENDER_EMAIL))
    
    msg['To'] = Header(RECEIVER_EMAIL, 'utf-8')
    msg['Subject'] = Header(f"市场警报：{len(coins)} 个币快速上涨", 'utf-8')

    # --- 邮件发送部分（和原来一样，无需改动） ---
    try:
        logging.info("正在连接SMTP服务器发送邮件...")
        # 使用 smtplib.SMTP 连接 587 端口
        server = smtplib.SMTP(SMTP_HOST, 587)
        server.starttls() # 建立安全连接
        
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        server.sendmail(SENDER_EMAIL, [RECEIVER_EMAIL], msg.as_string())
        server.quit() # 关闭连接
        
        logging.info(f"邮件发送成功，已通知 {RECEIVER_EMAIL}")
    except Exception as e:
        error_message = str(e)
        logging.error(f"邮件发送失败: {error_message}")


def main():
    logging.info("启动 OKX 市场监控...")
    while True:
        logging.info(f"开始新一轮扫描 (间隔: {SCAN_INTERVAL} 秒)...")
        start = time.time()
        coins = scan_market()
        send_email_alert(coins)
        cost = time.time() - start
        logging.info(f"本轮扫描耗时: {cost:.2f} 秒")
        logging.info(f"将休眠 {SCAN_INTERVAL} 秒...")
        time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    main()
