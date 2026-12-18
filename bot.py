import anthropic
import httpx
import xmlrpc.client
import ssl
import random
import re
import os
import io
import unicodedata
from datetime import datetime, timezone, timedelta
import time
import sys
import socket
from PIL import Image, ImageDraw, ImageFont

# Claude API無応答での長時間ハング対策（programming-kenja / hp-chiba で実証済みの設定を横展開）。
# 全ネット処理の安全網。これが無いと httpx のリトライが積み上がり、workflow の timeout-minutes:20 に
# 達して GitHub に cancelled される。cancelled は failure ではないため retry_on_failure.yml も
# Layer3監視も発火せず、「実行はされたが記事は作られていない日」が無音で発生する。
# 実測（2026-07-17）: tenshoku 7/11・7/14・7/17 / toushi 7/11・7/12 / card 7/17 / funabashi 7/17 が
# いずれも1220秒＝20分ちょうどで cancelled。常態は130〜176秒。
socket.setdefaulttimeout(180)

# GitHub Actions（本番cron）ではSSL証明書検証を有効化。ローカル(AvastのTLS傍受等)実行時のみ無効化。
_SSL_VERIFY = os.environ.get("GITHUB_ACTIONS") == "true"

JST = timezone(timedelta(hours=9))


def get_existing_future_dates(server):
    """既存future投稿の日付(YYYYMMDD)セット"""
    try:
        posts = server.wp.getPosts(0, WP_USERNAME, WP_APP_PASSWORD,
            {"post_status": "future", "number": 50, "post_type": "post"})
        dates = set()
        for p in posts:
            pd = p.get("post_date")
            if pd is None:
                continue
            pd_str = str(pd)
            if len(pd_str) >= 8:
                dates.add(pd_str[:8])
        return dates
    except Exception as e:
        print(f"[WARN] 既存future取得失敗: {e}")
        return set()


def fix_missed_posts(server):
    """過去日付のままfuture状態で残っている投稿を強制publish化（現在時刻に日付更新）"""
    try:
        posts = server.wp.getPosts(0, WP_USERNAME, WP_APP_PASSWORD,
            {"post_status": "future", "number": 50, "post_type": "post",
             "orderby": "post_date", "order": "ASC"})
        now = datetime.now(JST)
        now_xmlrpc = xmlrpc.client.DateTime(now.strftime("%Y%m%dT%H:%M:%S"))
        fixed = 0
        for p in posts:
            pd = p.get("post_date")
            if pd is None:
                continue
            try:
                pd_dt = datetime.strptime(str(pd), "%Y%m%dT%H:%M:%S").replace(tzinfo=JST)
                if pd_dt < now - timedelta(minutes=10):
                    print(f"[ALERT] Missed Schedule発見: ID={p['post_id']} date={pd} title={p.get('post_title','')[:40]}")
                    server.wp.editPost(0, WP_USERNAME, WP_APP_PASSWORD, p['post_id'],
                        {"post_status": "publish", "post_date": now_xmlrpc})
                    print(f"  → 強制publish化完了（date={now.strftime('%Y-%m-%d %H:%M')}）")
                    fixed += 1
            except Exception as e:
                print(f"  パース失敗 ID={p.get('post_id')}: {e}")
        if fixed > 0:
            print(f"[INFO] Missed Schedule {fixed}件を自動修復")
        return fixed
    except Exception as e:
        print(f"[WARN] missed posts check失敗: {e}")
        return 0


def get_publish_datetime_safe(server):
    """重複しない次の20:00 JST スロット（既存futureを避けて翌日以降にシフト）"""
    now = datetime.now(JST)
    target = now.replace(hour=20, minute=0, second=0, microsecond=0)
    if now.hour >= 22:
        target += timedelta(days=1)
    existing = get_existing_future_dates(server)
    while target.strftime("%Y%m%d") in existing:
        print(f"[INFO] {target.strftime('%Y-%m-%d')} 既存予約あり、翌日にシフト")
        target += timedelta(days=1)
    return target


def retry(func, *args, attempts=3, wait=20, label="", **kwargs):
    """失敗時に最大attempts回リトライ（指数バックオフ: 20秒→40秒→停止）"""
    for i in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            if i == attempts:
                print(f"[FAIL] {label} | 試行{i}/{attempts} 最終失敗: {e}")
                raise
            wait_sec = wait * (2 ** (i - 1))
            print(f"[WARN] {label} | 試行{i}/{attempts} 失敗: {e}")
            print(f"       {wait_sec}秒後にリトライします...")
            time.sleep(wait_sec)


def validate_article(html, min_chars=1500):
    """生成記事の品質チェック"""
    if not html or len(html) < min_chars:
        raise ValueError(
            f"記事が短すぎます ({len(html) if html else 0}文字 / 最低{min_chars}文字必要)"
        )
    if "<h1" not in html.lower():
        raise ValueError("H1タグが見つかりません（記事生成失敗の可能性）")
    print(f"[OK] 記事バリデーション通過 ({len(html)}文字)")
    return True


def check_env(keys):
    """必要な環境変数の存在確認（起動時に必ず実行）"""
    missing = [k for k in keys if not os.environ.get(k)]
    if missing:
        print(f"[FATAL] 環境変数未設定: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)
    print(f"[OK] 環境変数確認: {', '.join(keys)}")



WP_URL = "https://toushi-kenja.com"
CLAUDE_API_KEY = os.environ["CLAUDE_API_KEY"]
WP_USERNAME = os.environ["TOUSHI_WP_USERNAME"]
WP_APP_PASSWORD = os.environ["TOUSHI_WP_APP_PASSWORD"]

# A8.net・もしもアフィリエイトのFX・証券口座リンク（承認後に差し替え）
AFFILIATE_LINKS = {
    "XServer VPS for FX プレミアム": "https://px.a8.net/svt/ejp?a8mat=4B3U75+805VVU+CO4+44UKYA",
    "シンクラウドデスクトップ for FX": "https://px.a8.net/svt/ejp?a8mat=4B3U75+893DYI+5GDG+HV7V6",
    "FXTF（ゴールデンウェイ・ジャパン）": "https://px.a8.net/svt/ejp?a8mat=4B3U75+89OTKA+48D0+6A4FM",
    "シストレセレクト365（FX自動売買）": "https://px.a8.net/svt/ejp?a8mat=4B3U75+8BH4DM+34QW+BWVTE",
    "ヒロセ通商 LION FX": "https://px.a8.net/svt/ejp?a8mat=4B3U75+79YT9M+1FOU+62MDE",
    "松井証券": "https://px.a8.net/svt/ejp?a8mat=4B3U75+8TXK4Q+3XCC+6AZAQ",
    "JFX（2025年オリコン顧客満足度FX総合1位）": "https://px.a8.net/svt/ejp?a8mat=4B3U75+8EGAEI+25B2+5YZ76",
    "ALTERNA（オルタナ・三井物産グループデジタル証券）": "https://px.a8.net/svt/ejp?a8mat=4B3U75+9713FU+5PYG+5YJRM",
    "セントラル短資FX（老舗短資系のFX口座）": "https://click.j-a-net.jp/2450594/528989/",
    # 不動産投資系
    "クロスハウス（不動産管理・空室対策）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+9FD5WQ+4EZ2+NTJWY",
    "JPリターンズ（マンション投資・無料面談）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+AP7JHM+40OC+BWVTE",
    "JPリターンズ（マンション投資・個別面談）": "https://h.accesstrade.net/sp/cc?rk=0100py6x00ot1y",
    "JPリターンズ（マンション投資・動画視聴）": "https://h.accesstrade.net/sp/cc?rk=0100pgkc00ot1y",
    "不動産投資ドットコム（企業比較・紹介）": "https://af.moshimo.com/af/c/click?a_id=5580543&p_id=3600&pc_id=8700&pl_id=50665",
    "音羽トレンディ（新築一戸建・仲介手数料無料）": "https://af.moshimo.com/af/c/click?a_id=5580542&p_id=4123&pc_id=10449&pl_id=56548",
    "Oh!Ya（不動産投資一括資料請求）": "https://af.moshimo.com/af/c/click?a_id=5580538&p_id=4996&pc_id=13383&pl_id=66149",
    "Oh!Ya（不動産投資無料相談）": "https://af.moshimo.com/af/c/click?a_id=5580537&p_id=4998&pc_id=13387&pl_id=66153",
    "リフォームガイド（マンションリノベーション）": "https://af.moshimo.com/af/c/click?a_id=5580535&p_id=5572&pc_id=15281&pl_id=71782",
    "LOCALGOAT（AI検索時代の店舗集客AIO×MEO×SNS）": "https://af.moshimo.com/af/c/click?a_id=5580529&p_id=7521&pc_id=21723&pl_id=94332",
    "トウシェル（無料の不動産投資相談）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+BUAG8A+20NK+ZQV5U",
    "借地権 無料相談ドットコム": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+AVRB56+5TEW+5YRHE",
    "訳あり物件買取センター（借地権の買取〜売却）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+AWCQQY+5TF6+5YJRM",
    "ミライアス スマート仲介（マンション・戸建・土地査定）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+CC5GDM+4I6M+5YJRM",
    "ウェルスコーチ（不動産投資会社の一括比較）": "https://px.a8.net/svt/ejp?a8mat=4B3WJ8+BIZ7QI+1LP8+15OK2A",
    "DMM FX（初心者向けFX口座）": "https://h.accesstrade.net/sp/cc?rk=01004ixl00ot1y",
    "ザイFX！投資戦略メルマガ": "https://h.accesstrade.net/sp/cc?rk=0100p78p00ot1y",
    "フジトミ証券 シストレセレクト365（FX自動売買）": "https://h.accesstrade.net/sp/cc?rk=0100ms9100ot1y",
    "DMM 株（DMM.com証券）": "https://h.accesstrade.net/sp/cc?rk=0100mkk200ot1y",
    "TOSSY（投資サービス）": "https://h.accesstrade.net/sp/cc?rk=0100q1qf00ot1y",
    "Funds（ファンズ・貸付投資）": "https://h.accesstrade.net/sp/cc?rk=0100nc2600ot1y",
    "FXブロードネット": "https://h.accesstrade.net/sp/cc?rk=01002z1400ot1y",
    "ファイナンシャルアカデミー（お金の教養・投資スクール）": "https://af.moshimo.com/af/c/click?a_id=5580541&p_id=4629&pc_id=12135&pl_id=61676",
    "岩井コスモ証券（ネット取引）": "https://h.accesstrade.net/sp/cc?rk=0100ip8800ot1y",
    "相続アシスト（相続税申告・手続き一括代行）": "https://af.moshimo.com/af/c/click?a_id=5580531&p_id=7301&pc_id=20977&pl_id=91952",
    "NEWDOOR（ゲイのためのお金の相談所・無料面談）": "https://af.moshimo.com/af/c/click?a_id=5611104&p_id=7248&pc_id=20788&pl_id=91278",
    "DMM CFD（DMM.com証券・全銘柄取引手数料0円のCFD）": "https://click.j-a-net.jp/2450594/405008/",
    "外為オンライン（年間取引高No.1・FX）": "https://click.j-a-net.jp/2450594/71348/",
    "ファイナンシャルアカデミー（マネースクール無料体験）": "https://af.moshimo.com/af/c/click?a_id=5611113&p_id=4627&pc_id=12127&pl_id=61670",
    "ファイナンシャルアカデミー 株式投資スクール（無料体験セミナー）": "https://af.moshimo.com/af/c/click?a_id=5611114&p_id=4628&pc_id=12131&pl_id=61673",
    # 2026-12-19 もしも 新規提携承認分
    "ABCash Boot Camp（投資の集中講座・無料セミナー）": "https://af.moshimo.com/af/c/click?a_id=5979838&p_id=7847&pc_id=22756&pl_id=97772",
}

KEYWORDS = [
    # ═══ Tier1: SD≤20 即ランクイン狙い ═══
    "FX 口座開設 ボーナス おすすめ",                 # Vol:2,400  SD:12  CPC:¥3,335
    "FX 複利計算 シミュレーション",                  # Vol:1,600  SD:15  CPC:¥3,335
    "FX 損失 確定申告 申告方法",                     # Vol:1,600  SD:16  CPC:¥3,335
    "FX 税金 確定申告 やり方",                       # Vol:8,100  SD:17  CPC:¥3,335
    "FX 手法 初心者 おすすめ",                       # Vol:880    SD:17  CPC:¥1,175
    "FX 口座開設 おすすめ 初心者",                   # Vol:210    SD:20  CPC:¥2,190
    # ═══ Tier2: SD 21-35 中期攻略（NISA系新規追加）═══
    "FX 口座 おすすめ 比較 2026",                    # Vol:2,400  SD:26  CPC:¥3,335
    "FX チャートパターン 種類 見方",                  # Vol:1,600  SD:26  CPC:¥1,000
    "NISA おすすめ 銘柄 2026 初心者",                # Vol:8,100  SD:28  CPC:¥90
    "FX 初心者 おすすめ 口座",                       # Vol:720    SD:30  CPC:¥1,175
    "FX 自動売買 おすすめ EA",                       # Vol:1,300  SD:32  CPC:¥1,692
    "投資信託 おすすめ 初心者 少額",                  # Vol:590    SD:34  CPC:¥315
    "FX インジケーター おすすめ 初心者",              # Vol:1,300  SD:34  CPC:¥1,000
    "FX レバレッジ 最大 規制 仕組み",                 # Vol:1,000  SD:34  CPC:¥1,000
    "FX スプレッド 比較 最狭 2026",                   # Vol:1,000  SD:35  CPC:¥1,000
    "FX 取引時間 市場 24時間",                        # Vol:880    SD:35  CPC:¥500
    "楽天証券 FX 評判 スプレッド",                    # Vol:1,900  SD:36  CPC:¥1,000
    "FX スキャルピング 口座 おすすめ",                # Vol:2,400  SD:36  CPC:¥1,500
    "FX 少額 1万円 始め方",                           # Vol:260    SD:36  CPC:¥1,818
    "証券口座 おすすめ 2026 初心者",                  # Vol:2,400  SD:30  CPC:¥500
    "ネット証券 比較 手数料 ランキング",               # Vol:3,600  SD:32  CPC:¥500
    "SBI証券 評判 口コミ 2026",                       # Vol:4,400  SD:28  CPC:¥500
    "楽天証券 評判 口コミ 2026",                      # Vol:4,400  SD:28  CPC:¥500
    "つみたてNISA 銘柄 おすすめ 2026",                # Vol:2,400  SD:28  CPC:¥300
    "NISA 口座 どこがいい 比較 2026",                 # Vol:9,900  SD:39  CPC:¥389
    "株 おすすめ 初心者 銘柄",                        # Vol:14,800 SD:33  CPC:¥184
    # ═══ Tier3: SD 36-50 長期戦 ═══
    "FX チャート 見方 初心者 基本",                   # Vol:12,100 SD:42  CPC:¥500
    "FX アプリ おすすめ スマホ 2026",                  # Vol:1,300  SD:44  CPC:¥500
    "FX スワップポイント おすすめ 長期",               # Vol:1,300  SD:45  CPC:¥500
    "NISA 始め方 口座開設 手順",                       # Vol:12,100 SD:45  CPC:¥403
    "投資 初心者 何から始める",                        # Vol:8,100  SD:42  CPC:¥256
    "GMOクリック証券 評判 口コミ FX",                  # Vol:2,400  SD:38  CPC:¥1,000
    "SBI FXトレード 評判 スプレッド",                  # Vol:1,600  SD:38  CPC:¥1,000
    "外為どっとコム 評判 特徴",                        # Vol:1,000  SD:35  CPC:¥500
    "みんなのFX 評判 スワップ",                        # Vol:1,000  SD:35  CPC:¥500
    "FX デイトレード 手法 初心者",                     # Vol:590    SD:38  CPC:¥500
    "FX 勝率 上げる 方法 コツ",                        # Vol:390    SD:40  CPC:¥300
    "マネックス証券 評判 特徴 NISA",                   # Vol:1,000  SD:30  CPC:¥300
    "FX ロット 計算 方法 初心者",                      # Vol:880    SD:38  CPC:¥300
    "iDeCo 証券会社 選び方 比較",                      # Vol:1,600  SD:35  CPC:¥300
    # ═══ Tier4: 飽和対策の追加（NISA/株/証券会社の別軸）═══
    "新NISA 成長投資枠 おすすめ 銘柄",
    "高配当株 おすすめ 日本株 2026",
    "米国株 おすすめ 初心者 買い方",
    "ETF おすすめ 初心者 比較",
    "FX ドル円 予想 見通し 2026",
    "FX MT4 使い方 初心者",
    "松井証券 評判 口コミ 2026",
    "積立投資 毎月 いくら やり方",
    "配当金 生活 いくら 必要",
    "ロボアドバイザー おすすめ 比較",
    "純金 積立 おすすめ 比較",
    "投資 勉強 本 初心者 おすすめ",
    "auカブコム証券 評判 口コミ",
    # ═══ KW在庫投入（2026-07-17・出典: kw_inventory_20260623.md＝Ubersuggest解約前の最終実測値）═══
    "楽天証券 NISA 始め方 手順",            # Vol:1,000  SD:39  ★Transactional・開設導線
    "SBI証券 始め方 口座開設 手順",          # Vol:590    SD:28  開設導線
]


def _make_server():
    """XML-RPC接続を作る（投稿と同じ経路＝本番から確実に到達できる）"""
    context = ssl.create_default_context()
    if not _SSL_VERIFY:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return xmlrpc.client.ServerProxy(WP_URL + "/xmlrpc.php", context=context)


def _fetch_titles_by_status(status):
    """指定ステータスの投稿タイトルをXML-RPCで全件取得（100件ずつページ送り）"""
    titles = []
    try:
        server = _make_server()
        offset = 0
        while True:
            posts = server.wp.getPosts(0, WP_USERNAME, WP_APP_PASSWORD,
                {"post_status": status, "number": 100, "offset": offset,
                 "post_type": "post"})
            if not posts:
                break
            titles += [p.get("post_title", "") for p in posts if p.get("post_title")]
            if len(posts) < 100:
                break
            offset += 100
    except Exception as e:
        global _TITLE_FETCH_FAILED
        _TITLE_FETCH_FAILED = True
        print(f"[WARN] {status}投稿のタイトル取得失敗: {e}")
    return titles


def _fetch_existing_titles():
    """公開済み投稿のタイトル一覧を取得。

    以前は REST(wp-json) で取得していたが、GitHub Actions からのRESTアクセスは遮断され、
    本番では常に0本が返っていた（実ログ「[INFO] 重複判定の照合対象: 公開0本」。同じ取得を
    ローカルから行うと48本返る）。その結果、重複判定は本番で一度も機能せず、全KWが未投稿扱い
    ＝実質ランダム選択となって同一テーマを量産していた（funabashi「西船橋の外壁塗装業者
    おすすめ比較7選」が4本、card「JCBゴールドカードおすすめ」が5本など）。
    投稿と同じXML-RPC経路に統一して確実に取得する（2026-07-17 P0止血）。
    """
    return _fetch_titles_by_status("publish")


def _fetch_queued_titles():
    """予約(future)・下書き(draft)・保留(pending)投稿のタイトルを取得。

    公開済みだけ見ると自分が予約キューに積んだ記事が重複判定から漏れる。予約は20:00公開＋
    日付衝突で翌日送りのためキューは常時1〜2日分たまり、同じKWを連日選ぶ原因になる。
    """
    titles = []
    for status in ("future", "draft", "pending"):
        titles += _fetch_titles_by_status(status)
    return titles


class TitleFetchError(RuntimeError):
    """既存タイトルの取得に失敗したことを表す。重複判定ができない＝投稿してはいけない。"""


_TITLE_FETCH_FAILED = False


_KNOWN_TITLES_CACHE = None


def _all_known_titles():
    """公開済み＋予約キューの全タイトル（1実行内でキャッシュ）。

    取得に1つでも失敗したら例外を投げて投稿を止める。照合対象が欠けたまま選ぶと
    全KWが「未投稿」扱いになり、実質ランダム選択＝重複記事の量産に逆戻りするため。
    2026-07-17 card の本番runで xmlrpc.php への接続が全滅し「公開0本 + 予約/下書き0本 = 0本」
    →「未投稿キーワードから選択（候補 62/62）」が実際に発生した（画像アップロードも落ちたため
    投稿には至らなかったが、画像が通っていれば重複記事が生まれていた）。
    接続不良は一時的なことが多いので、黙ってスキップせず例外で落とす。そうすればワークフローが
    failure になり、失敗アラートが飛んで代表が気づける（正常な枯渇＝SKIP-DUP とは区別する）。
    """
    global _KNOWN_TITLES_CACHE
    if _KNOWN_TITLES_CACHE is None:
        published = _fetch_existing_titles()
        queued = _fetch_queued_titles()
        if _TITLE_FETCH_FAILED:
            raise TitleFetchError(
                "既存タイトルの取得に失敗したため重複判定ができません。"
                "照合せずに投稿すると重複記事を量産するため中止します。"
                "（WordPressへの接続不良の可能性。時間をおいて再実行してください）")
        _KNOWN_TITLES_CACHE = published + queued
        print(f"[INFO] 重複判定の照合対象: 公開{len(published)}本 + 予約/下書き{len(queued)}本 = {len(_KNOWN_TITLES_CACHE)}本")
    return _KNOWN_TITLES_CACHE


def _norm(s):
    """タイトル/KWの正規化: NFKC・小文字化・年号除去・記号/空白除去"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"20\d{2}", "", s)
    s = re.sub(r"[\s　【】\[\]()（）｜|・、。,.!！?？~〜\-—–_/／:：;；\"'’”「」]", "", s)
    return s


def _ident_tokens(kw):
    """KWの識別トークン。ブランド語尾「カード」は残り2字以上の時だけ落とす。

    語尾除去の対象は4bot共通で「カード」のみ（card-kenjaで実証済みの実装をそのまま使う）。
    投資系KWのブランド語尾「証券」は落とさない：「ネット証券」→「ネット」のように
    汎用語へ潰れ、無関係な記事で既出と誤判定してKWを枯渇させるため（下記の旧実装の
    失敗モードと同じ穴になる）。
    """
    tokens = []
    for t in (kw or "").split():
        n = _norm(t)
        if not n:
            continue
        if n.endswith("カード") and len(n) > 4:
            n = n[:-3]
        if n:
            tokens.append(n)
    return tokens


def _title_already_known(title):
    """生成タイトルが既存記事と正規化後に完全一致すれば重複とみなす（最後の砦）。

    類似度による判定は採用しない。実測でANAカード記事とJALカード記事の類似度が0.765、
    実際の重複ペアが0.659〜0.800と分離不能で、正当な別記事を止める危険があるため。
    """
    nt = _norm(title)
    if not nt:
        return False
    return any(_norm(t) == nt for t in _all_known_titles())


_KW_FREQ = {}
for _kw in KEYWORDS:
    for _t in set(_ident_tokens(_kw)):
        _KW_FREQ[_t] = _KW_FREQ.get(_t, 0) + 1


# 汎用修飾語＝「何について書くか」ではなく「どういう切り口か」を表す語。
# 単独では記事の主題を特定できないため、1語だけの署名には使わない。
# 実害の例: KW「船橋市 屋根塗装 料金 単価 相場」で「料金」を単独署名にすると、屋根塗装とは
# 無関係な「外壁ひび割れ補修…症状別の料金と業者選び」に誤ヒットし、存在しない重複を理由に
# 投稿を止めてしまう（2026-07-17 実測。屋根塗装単体の記事は48本中0本だった）。
_GENERIC_SIG_NG = {
    "料金", "単価", "相場", "費用", "価格", "手順", "方法", "流れ", "比較", "選び方",
    "おすすめ", "注意点", "ポイント", "コツ", "理由", "対策", "基準", "違い", "種類",
    "一覧", "まとめ", "ランキング", "目安", "期間", "タイミング", "条件", "徹底", "完全",
    "最新", "実際",
}


def _keyword_already_posted(kw, titles):
    """KWの識別トークンの「署名」で既出を判定する。

    署名の作り方: KEYWORDS 全体で1回しか出てこないトークン（＝そのテーマ固有語）のうち、
    汎用修飾語(_GENERIC_SIG_NG)を除いたものがあれば、それを署名とし既存タイトルのどれかに
    現れれば既出とみなす。該当が無ければ最も希少な2語（KEYWORDS内の出現数→タイトル内の
    出現数の順で希少なもの）の両方一致で判定する。

    「KWの全単語がタイトルに含まれるか」で判定してはならない。AI生成タイトルは元KWの語を
    そのまま全部は含まないため（例: KW『ホームページ 制作費用 内訳 何にかかる』に対し
    タイトルは「何にいくらかかる」と書き換わる）、全語一致では既出を取りこぼして重複を生む。
    本方式は hp-chiba-bot の先行実装（頻度署名）に、表記ゆれ対策の正規化と汎用修飾語の除外を
    足したもの。実データ12ケース（既知の重複7・通すべき3・過剰ブロック1・実在記事1）で
    12/12 正解を確認（2026-07-17）。
    """
    tokens = _ident_tokens(kw)
    if not tokens:
        return False
    ntitles = [_norm(t) for t in titles]
    unique = [t for t in tokens if _KW_FREQ.get(t, 0) == 1 and t not in _GENERIC_SIG_NG]
    if unique:
        return any(any(t in nt for t in unique) for nt in ntitles)

    def _df(tok):
        return sum(1 for nt in ntitles if tok in nt)

    rare2 = sorted(set(tokens), key=lambda t: (_KW_FREQ.get(t, 0), _df(t), t))[:2]
    return any(all(t in nt for t in rare2) for nt in ntitles)


def choose_keyword():
    """既出テーマを避けてキーワードを選ぶ。

    同一キーワードの再選択による類似記事の量産（スラッグ -2 重複・共食い）を防ぐ。
    照合対象は公開済みだけでなく予約(future)/下書き/保留キューも含む。
    全キーワードが投稿済み/予約済みなら None を返し、当日は投稿しない
    （randomフォールバックは確実に重複を生むため 2026-07-17 に廃止）。
    """
    titles = _all_known_titles()
    fresh = [kw for kw in KEYWORDS if not _keyword_already_posted(kw, titles)]
    if not fresh:
        print(f"[SKIP-DUP] 全{len(KEYWORDS)}キーワードが投稿済み/予約済みです。"
              f"重複記事の量産を避けるため本日は投稿しません。KEYWORDS の補充が必要です。")
        return None
    chosen = random.choice(fresh)
    print(f"[INFO] 未投稿キーワードから選択（候補 {len(fresh)}/{len(KEYWORDS)}）: {chosen}")
    # KEYWORDS内の固定年号(2026等)を当年に自動置換し、翌年の陳腐化を防ぐ
    return re.sub(r'20\d{2}', str(datetime.now(JST).year), chosen)


def get_font(size):
    font_paths = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/noto-cjk/NotoSansCJKjp-Bold.otf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKjp-Bold.otf",
        "C:/Windows/Fonts/YuGothB.ttc",
        "C:/Windows/Fonts/meiryo.ttc",
        "C:/Windows/Fonts/msgothic.ttc",
    ]
    for fp in font_paths:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def wrap_text(draw, text, font, max_width):
    lines = []
    current = ""
    for char in text:
        test = current + char
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = test
        else:
            if current:
                lines.append(current)
            current = char
    if current:
        lines.append(current)
    return lines


def generate_eyecatch_legacy(title, kw):
    W, H = 1200, 630
    img = Image.new("RGB", (W, H))
    draw = ImageDraw.Draw(img)

    # ネイビー×ゴールド（投資・金融テーマ）
    bg_start = (10, 20, 60)
    bg_end = (20, 40, 100)
    accent = (212, 175, 55)

    for y in range(H):
        r = int(bg_start[0] + (bg_end[0] - bg_start[0]) * y / H)
        g = int(bg_start[1] + (bg_end[1] - bg_start[1]) * y / H)
        b = int(bg_start[2] + (bg_end[2] - bg_start[2]) * y / H)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    draw.rectangle([0, 0, W, 10], fill=accent)
    draw.rectangle([0, H - 10, W, H], fill=accent)

    # キーワードバッジ
    font_badge = get_font(28)
    badge_text = f"#{kw}"
    bbox = draw.textbbox((0, 0), badge_text, font=font_badge)
    bw, bh = bbox[2] - bbox[0] + 30, bbox[3] - bbox[1] + 16
    draw.rounded_rectangle([60, 55, 60 + bw, 55 + bh], radius=18, fill=accent)
    draw.text((75, 63), badge_text, font=font_badge, fill=(10, 20, 60))

    # サイト名
    font_site = get_font(26)
    site_text = "投資の賢者 | toushi-kenja.com"
    bbox = draw.textbbox((0, 0), site_text, font=font_site)
    draw.text((W - bbox[2] + bbox[0] - 60, 68), site_text, font=font_site, fill=(212, 175, 55))

    # タイトル（折り返し・自動フォントサイズ）
    margin = 80
    max_w = W - margin * 2
    chosen_lines, chosen_size = [], 48
    for fs in [64, 56, 48, 40, 34]:
        font_t = get_font(fs)
        lines = wrap_text(draw, title, font_t, max_w)
        total_h = len(lines) * (fs + 18)
        if total_h <= 320 and len(lines) <= 4:
            chosen_lines, chosen_size = lines, fs
            break

    font_title = get_font(chosen_size)
    total_h = len(chosen_lines) * (chosen_size + 18)
    start_y = (H - total_h) // 2 + 25
    for i, line in enumerate(chosen_lines):
        bbox = draw.textbbox((0, 0), line, font=font_title)
        x = (W - (bbox[2] - bbox[0])) // 2
        y = start_y + i * (chosen_size + 18)
        draw.text((x + 3, y + 3), line, font=font_title, fill=(0, 0, 0))
        draw.text((x, y), line, font=font_title, fill=(255, 255, 255))

    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=85, method=6)
    return buf.getvalue()


def generate_eyecatch_v2(title, kw):
    """ダーク×ゴールドの新デザイン。中央寄せ・自動フィット・単語非分割・バランス重視。
    黄色枠は「○選」優先、無ければ記事固有キャッチ(generate_accent_copy)をClaudeが判断。"""
    W, H = 1200, 630
    SITE_LABEL = "投資の賢者 | toushi-kenja.com"
    ACCENT_FALLBACK = "初心者から始める資産形成"  # 「○選」が無い記事で黄色枠に入れる最終保険
    YELLOW = (247, 201, 35)
    WHITE = (255, 255, 255)
    MUTED = (165, 168, 178)
    BG_TOP = (28, 28, 33)
    BG_BOT = (12, 12, 15)

    img = Image.new("RGB", (W, H))
    draw = ImageDraw.Draw(img)
    # 背景：ダークチャコール縦グラデ
    for y in range(H):
        r = int(BG_TOP[0] + (BG_BOT[0] - BG_TOP[0]) * y / H)
        g = int(BG_TOP[1] + (BG_BOT[1] - BG_TOP[1]) * y / H)
        b = int(BG_TOP[2] + (BG_BOT[2] - BG_TOP[2]) * y / H)
        draw.line([(0, y), (W, y)], fill=(r, g, b))
    # 軽いビネット（四隅を沈める）
    vig = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    vd = ImageDraw.Draw(vig)
    for i, a in enumerate((50, 34, 20, 10)):
        m = i * 26
        vd.rectangle([m, m, W - m, H - m], outline=(0, 0, 0, a), width=26)
    img = Image.alpha_composite(img.convert("RGBA"), vig).convert("RGB")
    draw = ImageDraw.Draw(img)
    # 内側の細い白フレーム
    draw.rounded_rectangle([26, 26, W - 26, H - 26], radius=14,
                           outline=WHITE, width=3)
    # キーワードバッジ（黄ピル・左上）
    fb = get_font(30)
    badge = f"#{kw}"
    bw = draw.textlength(badge, font=fb)
    draw.rounded_rectangle([64, 60, 64 + bw + 40, 60 + 52], radius=26, fill=YELLOW)
    draw.text((84, 70), badge, font=fb, fill=(20, 20, 24))
    # サイト名（右上・控えめ）
    fsf = get_font(24)
    sw = draw.textlength(SITE_LABEL, font=fsf)
    draw.text((W - sw - 64, 74), SITE_LABEL, font=fsf, fill=MUTED)
    # タイトル（中央寄せ・自動フィット・影付き）
    margin = 96
    max_w = W - margin * 2
    chosen, size = [], 40
    for fsz in [72, 64, 56, 50, 44, 40]:
        ft = get_font(fsz)
        ls = wrap_text(draw, title, ft, max_w)
        if len(ls) * (fsz + 18) <= 300 and len(ls) <= 3:
            chosen, size = ls, fsz
            break
    if not chosen:
        chosen, size = wrap_text(draw, title, get_font(40), max_w)[:3], 40
    ft = get_font(size)
    line_h = size + 18
    total_h = len(chosen) * line_h
    y = (H - total_h) // 2 + 24
    for line in chosen:
        lw = draw.textlength(line, font=ft)
        x = (W - lw) // 2
        draw.text((x + 3, y + 3), line, font=ft, fill=(0, 0, 0))   # 影
        draw.text((x, y), line, font=ft, fill=WHITE)
        y += line_h
    # タイトル下の黄色アクセントピル（常に表示・中央・黒文字）。優先順位：
    # ①タイトルの「○選」 ②記事生成時にClaudeが判断した記事固有キャッチ ③固定保険(ACCENT_FALLBACK)
    m_sen = re.search(r'(\d+)\s*選', title)
    if m_sen:
        accent_text = f"{m_sen.group(1)}選"
    else:
        accent_text = generate_accent_copy(title, kw) or ACCENT_FALLBACK
    print("黄色枠コピー:", accent_text)
    max_pill_w = W - 160
    fac = get_font(34)
    for afs in (34, 30, 26, 22):
        fac = get_font(afs)
        abbox = draw.textbbox((0, 0), accent_text, font=fac)
        if (abbox[2] - abbox[0]) + 56 <= max_pill_w:
            break
    atw = abbox[2] - abbox[0]
    ath = abbox[3] - abbox[1]
    pill_w, pill_h = atw + 56, 56
    apx = (W - pill_w) // 2
    apy = y + 8
    draw.rounded_rectangle([apx, apy, apx + pill_w, apy + pill_h],
                           radius=pill_h // 2, fill=YELLOW)
    draw.text((apx + (pill_w - atw) // 2 - abbox[0],
               apy + (pill_h - ath) // 2 - abbox[1]),
              accent_text, font=fac, fill=(20, 20, 24))
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=85, method=6)
    return buf.getvalue()


def generate_accent_copy(title, kw):
    """アイキャッチ黄色枠用の短いキャッチ(全角13字前後)を記事タイトルから生成。
    記事生成時にClaude（haiku・軽量）が記事内容に合わせて判断する。失敗時はNone（固定保険へ）。"""
    try:
        http_client = httpx.Client(verify=_SSL_VERIFY, timeout=60.0)
        client = anthropic.Anthropic(api_key=CLAUDE_API_KEY, http_client=http_client)
        prompt = (
            f"記事タイトル：{title}\n\n"
            "この記事のアイキャッチ画像のバッジに入れる短いキャッチコピーを1つだけ作ってください。\n"
            "条件：全角12文字以内／体言止め（名詞で終え、語の途中で切らない）／"
            "記事内容に即して読者がクリックしたくなる／"
            "記号・引用符・ハッシュタグ・「」・句点は付けない／日本語のみ／"
            "前置きや説明は書かずキャッチコピー本文だけを出力。"
        )
        msg = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=40,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(getattr(b, "text", "") for b in msg.content).strip()
        text = text.splitlines()[0].strip().strip("「」\"'# 　。!！") if text else ""
        if not text or len(text) > 16:
            return None
        return text
    except Exception as e:
        print("[WARN] アクセントコピー生成失敗→固定保険へ:", str(e))
        return None


# ===== アイキャッチ C案（v3・2026-12-13 代表決定）=====
# 左に題名、右のサイト色の斜めの面に「カテゴリの絵＋要点の言葉＋くわしく見る」。
# 絵はカテゴリごとに1つ（_EYE3_ICONS）。絵文字の字体が無い環境では絵を省く（失敗させない）。
_EYE3_SITE = "投資の賢者"
_EYE3_MAIN = (22, 48, 110)
_EYE3_ACCENT = (212, 167, 44)
_EYE3_FALLBACK = "はじめての資産運用"
_EYE3_ICONS = {'FX口座比較': '💹', '証券口座比較': '📈', '投資ノウハウ': '💰'}
_EYE3_DEFAULT_ICON = "💰"
_EYE3_EMOJI_FONTS = ["/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
                     "C:/Windows/Fonts/seguiemj.ttf"]


def _eye3_category(title, kw):
    try:
        return (get_categories(kw) or ['投資ノウハウ'])[0]
    except Exception:
        return ""


def _eye3_paste_emoji(img, ch, xy, size):
    ch = ch.replace("\ufe0f", "")
    for fp in _EYE3_EMOJI_FONTS:
        if not os.path.exists(fp):
            continue
        try:
            ef = ImageFont.truetype(fp, 109)
            e = Image.new("RGBA", (320, 320), (0, 0, 0, 0))
            ImageDraw.Draw(e).text((80, 80), ch, font=ef, embedded_color=True)
            bb = e.getbbox()
            if not bb:
                continue
            e = e.crop(bb).resize((size, size))
            img.paste(e, xy, e)
            return True
        except Exception as ex:
            print("[WARN] 絵文字の描画に失敗（絵なしで続行）:", str(ex))
    return False


def generate_eyecatch_v3(title, kw, accent=None):
    W, H = 1200, 630
    WHITE, DARK = (255, 255, 255), (20, 30, 40)
    img = Image.new("RGB", (W, H), WHITE)
    draw = ImageDraw.Draw(img)
    draw.polygon([(780, 0), (W, 0), (W, H), (680, H)], fill=_EYE3_MAIN)
    cat = _eye3_category(title, kw)
    head = f"{cat}｜{_EYE3_SITE}" if cat else _EYE3_SITE
    draw.text((70, 70), head, font=get_font(28), fill=_EYE3_MAIN)
    # 題名（左・幅600・最大4行）。頭と末尾の【…】（2026年最新 など）は絵では外す
    t = re.sub(r"^\s*【[^】]{0,20}】\s*", "", title)
    t = re.sub(r"\s*【[^】]{0,20}】\s*$", "", t) or title
    chosen, size = [], 44
    for fsz in (60, 56, 52, 48, 44):
        ls = wrap_text(draw, t, get_font(fsz), 600)
        if len(ls) <= 4:
            chosen, size = ls, fsz
            break
    if not chosen:
        chosen = wrap_text(draw, t, get_font(44), 600)[:4]
    ft = get_font(size)
    for i, line in enumerate(chosen):
        draw.text((70, 140 + i * (size + 22)), line, font=ft, fill=DARK)
    # 右の面：絵・要点の言葉・くわしく見る
    CX = 975
    _eye3_paste_emoji(img, _EYE3_ICONS.get(cat, _EYE3_DEFAULT_ICON), (CX - 75, 120), 150)
    draw = ImageDraw.Draw(img)
    key = (accent or (lambda m: f"{m.group(1)}選" if m else None)(re.search(r"(\d+)\s*選", title))
           or (generate_accent_copy(title, kw) if "generate_accent_copy" in globals() else None)
           or _EYE3_FALLBACK)
    ks = 46
    while ks > 28 and draw.textlength(key, font=get_font(ks)) > 330:
        ks -= 2
    fk = get_font(ks)
    if draw.textlength(key, font=fk) <= 330:
        kl = [key]
    else:
        cut = max(key.rfind("の", 0, len(key) // 2 + 3), key.rfind("・", 0, len(key) // 2 + 3))
        kl = [key[:cut + 1], key[cut + 1:]] if cut > 0 else wrap_text(draw, key, fk, 330)[:2]
    y0 = 345 - (len(kl) - 1) * 30
    for i, line in enumerate(kl):
        draw.text((CX - draw.textlength(line, font=fk) / 2, y0 + i * (ks + 16)), line, font=fk, fill=WHITE)
    draw.rounded_rectangle([CX - 150, 480, CX + 150, 540], radius=30, fill=_EYE3_ACCENT)
    fbt = get_font(28)
    draw.text((CX - draw.textlength("くわしく見る", font=fbt) / 2, 492), "くわしく見る", font=fbt, fill=WHITE)
    print("アイキャッチv3：カテゴリ=", cat, "要点=", key)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=85, method=6)
    return buf.getvalue()


def generate_eyecatch(title, kw):
    """C案(v3)→v2→legacy の順に試す。どれかが失敗しても投稿は止めない。"""
    try:
        return generate_eyecatch_v3(title, kw)
    except Exception as e:
        print("アイキャッチv3エラー→次の版にフォールバック:", str(e))
    try:
        return generate_eyecatch_v2(title, kw)
    except Exception as e:
        print("アイキャッチv2エラー→legacyにフォールバック:", str(e))
    return generate_eyecatch_legacy(title, kw)


def upload_media_xmlrpc(server, image_bytes, filename):
    def _upload():
        data = {
            'name': filename,
            'type': 'image/webp',
            'bits': xmlrpc.client.Binary(image_bytes),
            'overwrite': False,
        }
        result = server.wp.uploadFile(0, WP_USERNAME, WP_APP_PASSWORD, data)
        attachment_id = result.get('id')
        print("画像アップロード成功 ID:", attachment_id)
        return attachment_id
    try:
        return retry(_upload, label="画像アップロード", attempts=3, wait=10)
    except Exception as e:
        print("画像アップロード失敗（投稿は続行）:", str(e))
        return None


# ── CTA文脈一致（2026-07-17・programming-kenja / card-kenja で実証済みの方式を移植）─────────
# 旧実装は random.sample(list(AFFILIATE_LINKS...)) の純粋ランダム抽選だった。その結果、実記事で
# 「配当金生活」の記事に「リフォームガイド（マンションリノベーション）【公式】無料口座開設はこちら」、
# 「FX始め方」の記事に「LOCALGOAT（AI検索時代の店舗集客AIO×MEO×SNS）【公式】無料口座開設はこちら」
# が並んだ（実測）。KWのカテゴリに一致するプールからのみ抽選し、無関係案件を構造的に排除する。

# 案件名から読み取れる事実だけで分類する（推測で決めつけない）。判断に迷うものは general に置く。
_AFF_CAT_OVERRIDE = {
    # 名前に「FX」を含むがFX口座ではない周辺サービス（VPS/メルマガ）。fxプールには入れるが
    # CTA文言は口座開設にしない（_affiliate_cta_of で分岐）。
    "XServer VPS for FX プレミアム": "fx",
    "シンクラウドデスクトップ for FX": "fx",
    "ザイFX！投資戦略メルマガ": "fx",
    # 「デジタル証券」＝証券。名前から読めるのはそこまで。
    "ALTERNA（オルタナ・三井物産グループデジタル証券）": "stock",
    # DMM.com証券のCFD＝レバレッジ取引。FX記事と証券記事のどちらにも掛かるが、
    # 取引形態が近いFX側に置く。
    "DMM CFD（DMM.com証券・全銘柄取引手数料0円のCFD）": "fx",
    # 名前から投資対象・形態が特定できない、または口座系でないもの → general
    "TOSSY（投資サービス）": "general",
    "Funds（ファンズ・貸付投資）": "general",
    # 投資記事の文脈に合わない案件。既定プールにも各KWプールにも入れない（=出さない）。
    # 店舗集客マーケティング／解体工事／特定属性向けのお金の相談所は、
    # FX・証券・不動産投資のいずれの読者文脈とも一致しないため。
    "LOCALGOAT（AI検索時代の店舗集客AIO×MEO×SNS）": "excluded",
    "NEWDOOR（ゲイのためのお金の相談所・無料面談）": "excluded",
    # 不動産だが「投資」ではなく実物の売買・工事・権利・相続まわり。
    # realestate系KWのときだけ補完として出す（既定＝FX・証券からは外す）。
    "音羽トレンディ（新築一戸建・仲介手数料無料）": "property",
    "リフォームガイド（マンションリノベーション）": "property",
    "借地権 無料相談ドットコム": "property",
    "訳あり物件買取センター（借地権の買取〜売却）": "property",
    "ミライアス スマート仲介（マンション・戸建・土地査定）": "property",
    "相続アシスト（相続税申告・手続き一括代行）": "property",
}


def _affiliate_category_of(name):
    """AFFILIATE_LINKSのキー名（説明文）から案件カテゴリを推定。
    fx / stock / realestate / property / school / general / excluded。
    excluded はどのプールにも入れない＝投資記事の文脈に合わない案件を構造的に排除する。"""
    if name in _AFF_CAT_OVERRIDE:
        return _AFF_CAT_OVERRIDE[name]
    if any(w in name for w in ("スクール", "アカデミー", "セミナー", "教養")):
        return "school"
    if "不動産投資" in name or "マンション投資" in name:
        return "realestate"
    if any(w in name for w in ("FX", "外為", "CFD", "自動売買", "シストレ")):
        return "fx"
    if any(w in name for w in ("証券", "株", "投資信託")):
        return "stock"
    if "不動産" in name:
        return "realestate"
    return "general"


def _detect_kw_category(kw):
    """記事KWから読者カテゴリを判定（fx / stock / realestate / learn / default）。
    FXと証券の両方を含むKW（例「楽天証券 FX 評判 スプレッド」）はFX記事なのでfxを優先する。"""
    if any(w in kw for w in ("不動産", "マンション投資", "物件", "家賃", "大家", "アパート経営",
                             "リノベーション", "リフォーム", "借地", "相続")):
        return "realestate"
    if any(w in kw for w in ("FX", "為替", "ドル円", "スキャルピング", "MT4", "自動売買",
                             "レバレッジ", "スプレッド", "スワップ", "外為", "EA", "ロット",
                             "デイトレード", "チャートパターン", "通貨ペア", "CFD")):
        return "fx"
    if any(w in kw for w in ("NISA", "つみたて", "積立", "投資信託", "株", "銘柄", "証券",
                             "配当", "米国株", "ETF", "ロボアド", "iDeCo", "IPO", "純金")):
        return "stock"
    if any(w in kw for w in ("勉強", "スクール", "セミナー", "教養", "学ぶ", "独学")):
        return "learn"
    return "default"


def _affiliate_cta_of(name):
    """案件名から読み取れる事実に基づいてCTA文言を決める。
    全案件に「【公式】無料口座開設はこちら」を固定で付けていたのが誤り
    （不動産投資の面談やVPSに「口座開設」は事実に反する）。"""
    if any(w in name for w in ("VPS", "デスクトップ")):
        return "【公式】サービス詳細はこちら"
    if "メルマガ" in name:
        return "【公式】無料メルマガ登録はこちら"
    if any(w in name for w in ("スクール", "アカデミー", "セミナー", "教養")):
        return "【公式】無料体験・資料請求はこちら"
    if any(w in name for w in ("相談", "面談", "資料請求", "査定", "買取", "見積", "仲介",
                               "リノベーション", "比較・紹介", "紹介", "一括比較", "管理",
                               "空室対策", "動画視聴", "代行")):
        return "【公式】無料相談・資料請求はこちら"
    return "【公式】無料口座開設はこちら"


_AFF_HEADINGS = {
    "fx": "でおすすめのFX口座はこちら",
    "stock": "でおすすめの証券口座はこちら",
    "realestate": "で人気の不動産投資サービスはこちら",
    "learn": "で人気の投資スクール・証券口座はこちら",
    "default": "でおすすめのFX・証券口座はこちら",
}


def _affiliate_pool_for(cat, by_cat):
    """KWカテゴリに対する (主プール, 補完プール) を返す。
    主プールから優先的に抽選し、主プールが3件に満たないときだけ補完プールで埋める。
    主従を分けずに連結して一様抽選すると、案件数の多いFX(14件)が証券記事(6件)を数で押し流し、
    「配当金 生活」の記事のCTAが3件中2件FX口座になる（実測）。"""
    if cat == "fx":
        return by_cat.get("fx", []), by_cat.get("stock", [])
    if cat == "stock":
        return by_cat.get("stock", []), by_cat.get("fx", [])
    if cat == "realestate":
        return by_cat.get("realestate", []), by_cat.get("property", [])
    if cat == "learn":
        # schoolは3件しかなく、school単独を主にすると記事内2箇所のCTAが毎回同じ3件で並ぶ
        # （実測: 重複3.00/3）。学習記事は証券口座とも文脈が繋がるため主プールに含める。
        return by_cat.get("school", []) + by_cat.get("stock", []), by_cat.get("fx", [])
    # default＝FX・証券のみ（本サイトの主軸。無関係案件を構造的に排除）
    return by_cat.get("fx", []) + by_cat.get("stock", []), []



def _cta_heading_text(heading):
    """広告の見出しに記事KWを直書きしない（12/13 方針）。辞書の「で〜」の頭の「で」を外す。
    例：「で女性におすすめの…」→「女性におすすめの…」"""
    return heading[1:] if heading.startswith("で") else heading

def make_affiliate_html(kw):
    """記事KWに文脈一致する案件のみを抽選する。
    既定プール（default）は本サイトの主軸であるFX・証券口座のみ。不動産の実物売買/工事/権利系
    （property）とスクール（school）は該当KWのときだけ出し、excluded はどこにも出さない。"""
    cat = _detect_kw_category(kw)
    by_cat = {}
    for name in AFFILIATE_LINKS:
        by_cat.setdefault(_affiliate_category_of(name), []).append(name)
    main, supp = _affiliate_pool_for(cat, by_cat)
    main = list(main)
    supp = [n for n in supp if n not in set(main)]
    random.shuffle(main)
    random.shuffle(supp)
    ordered = main + supp
    if not ordered:  # フォールバック（万一空でも excluded は混ぜない）
        ordered = [n for n in AFFILIATE_LINKS
                   if _affiliate_category_of(n) != "excluded"]
        random.shuffle(ordered)
    pick = ordered[:3]
    heading = _AFF_HEADINGS.get(cat, _AFF_HEADINGS["default"])
    html = '<div style="background:#f8f4e0;padding:20px;margin:20px 0;border-radius:8px;border-left:4px solid #d4af37;">'
    html += f'<p style="font-weight:bold;font-size:16px;">▼ {_cta_heading_text(heading)}</p>'
    for name in pick:
        url = AFFILIATE_LINKS[name]
        html += f'<p>✅ <a href="{url}" target="_blank" rel="nofollow" style="color:#b8860b;font-weight:bold;">{name}{_affiliate_cta_of(name)}</a></p>'
    html += '</div>'
    return html


# 4サイト相互送客（自サイトを除く他3サイトへ誘導）
CROSS_SITES = [
    ("カードの賢者", "https://card-kenja.com", "お得なクレジットカード比較"),
    ("転職の賢者", "https://tenshoku-kenja.com", "転職エージェント徹底比較"),
    ("幸せの花道", "https://beauty-life.me", "30代からの暮らし・美容"),
    ("プログラミングの賢者", "https://programming-kenja.com", "未経験から学ぶプログラミング・IT転職"),
]


AUTHOR_PAGE_URL = WP_URL + "/著者プロフィール/"


def make_author_byline():
    """この記事を書いた人（著者ページへの導線・E-E-A-T）"""
    return (
        '<div style="border:1px solid #ddd;border-radius:8px;padding:16px;'
        'margin:24px 0;background:#fafafa;">'
        '<p style="margin:0;font-size:13px;color:#888;">この記事を書いた人</p>'
        '<p style="margin:4px 0;font-weight:bold;color:#0a1a4a;">まじこ（マルヒデ代表）</p>'
        '<p style="margin:0;font-size:13px;color:#555;">中卒・うつ病から生成AIで事業を立ち上げた実践者。Kindle著者。'
        f'<a href="{AUTHOR_PAGE_URL}" style="color:#b8860b;font-weight:bold;">プロフィール詳細 →</a></p>'
        '<p style="margin:8px 0 0;font-size:13px;color:#555;">📕 <a href="https://www.amazon.co.jp/dp/B0H29VZJVG">Kindle著書「生成AIが人生を変えた。」</a>　𝕏 <a href="https://x.com/ore_chusotsu">@ore_chusotsu</a></p>'
        '</div>'
    )


def make_cross_site_html():
    """マルヒデ系列サイトへの相互送客バナー"""
    cards = ""
    for name, url, desc in CROSS_SITES:
        cards += (
            f'<a href="{url}" target="_blank" rel="noopener" '
            f'style="display:block;padding:12px 16px;margin:8px 0;background:#fff;'
            f'border:1px solid #d4af37;border-radius:6px;text-decoration:none;color:#0a1a4a;">'
            f'<span style="font-weight:bold;">{name}</span>'
            f'<span style="font-size:12px;color:#666;display:block;">{desc}</span></a>'
        )
    return (
        '<div style="background:#f8f4e0;border-radius:8px;padding:20px;margin:32px 0;">'
        '<p style="font-weight:bold;font-size:15px;color:#0a1a4a;margin:0 0 8px;">'
        '📚 マルヒデの関連メディアもチェック</p>' + cards + '</div>'
    )


def make_related_html(server, current_title="", limit=3):
    """既存の公開記事からランダムに内部リンク（関連記事）を生成"""
    try:
        posts = server.wp.getPosts(0, WP_USERNAME, WP_APP_PASSWORD,
            {"post_status": "publish", "number": 30, "post_type": "post"})
        cand = [p for p in posts if p.get("post_title") and p.get("link")
                and p.get("post_title") != current_title]
        if not cand:
            return ""
        picks = random.sample(cand, min(limit, len(cand)))
        items = ""
        for p in picks:
            items += (f'<li style="margin:8px 0;"><a href="{p["link"]}" '
                      f'style="color:#b8860b;font-weight:bold;text-decoration:none;">'
                      f'{p["post_title"]}</a></li>')
        return ('<div style="background:#f5f5f5;border-left:4px solid #d4af37;'
                'border-radius:8px;padding:20px;margin:32px 0;">'
                '<p style="font-weight:bold;color:#0a1a4a;margin:0 0 10px;">あわせて読みたい</p>'
                f'<ul style="list-style:none;padding:0;margin:0;">{items}</ul></div>')
    except Exception as e:
        print(f"[WARN] 関連記事取得失敗（投稿は続行）: {e}")
        return ""


def make_jsonld(title, kw):
    """Article + BreadcrumbList の構造化データ（JSON-LD）"""
    import json as _json
    cats = get_categories(kw)
    cat = cats[0] if cats else "投資ノウハウ"
    today = datetime.now(JST).strftime("%Y-%m-%d")
    article = {
        "@context": "https://schema.org", "@type": "Article",
        "headline": title,
        "inLanguage": "ja",
        "author": {"@type": "Person", "name": "まじこ（マルヒデ代表）", "url": AUTHOR_PAGE_URL, "jobTitle": "マルヒデ代表", "description": "中卒・うつ病から生成AIで事業を立ち上げた実践者。Kindle著者。", "sameAs": ["https://www.amazon.co.jp/dp/B0H29VZJVG", "https://x.com/ore_chusotsu"]},
        "publisher": {"@type": "Organization", "name": "投資の賢者",
                      "url": WP_URL},
        "datePublished": today, "dateModified": today,
        "mainEntityOfPage": WP_URL,
    }
    breadcrumb = {
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "ホーム", "item": WP_URL},
            {"@type": "ListItem", "position": 2, "name": cat, "item": WP_URL},
            {"@type": "ListItem", "position": 3, "name": title},
        ],
    }
    return (f'<script type="application/ld+json">{_json.dumps(article, ensure_ascii=False)}</script>'
            f'<script type="application/ld+json">{_json.dumps(breadcrumb, ensure_ascii=False)}</script>')


def style_article_html(html):
    """Claude生成の素のHTML本文に視認性向上のインラインCSSを注入する。
    <style>ブロックは使わない（SWELL/プラグインで剥がれる・全体影響を避けるため）。
    既にstyle属性を持つタグはスキップ（二重付与防止）。呼び出し側でtry/exceptで囲み、
    失敗時は素のHTMLのまま投稿を続行すること（投稿は絶対止めない）。"""
    NAVY = "#0a1a4a"
    BLUE = "#d4af37"
    LEAD_BG = "#f8f4e0"
    # h2は class="swell-block-..." を付けてSWELLテーマのh2装飾（濃紺塗りつぶし背景＋
    # ::before上下線）をセレクタの除外条件で無効化し、bot.pyの可読デザインのみ効かせる。
    # （SWELL: h2:where(:not([class^="swell-block-"])...){background:濃紺;color:#fff} のため、
    #  上書きしないと bot.pyのcolor濃紺 と SWELL背景濃紺 が重なり色ダブりで読めなくなる）
    html = re.sub(r'<h2\b[^>]*>',
        f'<h2 class="swell-block-ckh2" style="background:#fff;font-size:22px;color:{NAVY};'
        f'border-left:7px solid {BLUE};border-bottom:3px solid {NAVY};'
        f'padding:6px 0 8px 12px;margin:46px 0 16px;line-height:1.5;">', html, flags=re.I)
    html = re.sub(r'<h3(?![^>]*style=)>',
        f'<h3 style="font-size:18px;color:{NAVY};border-left:4px solid {BLUE};'
        f'padding-left:10px;margin:28px 0 10px;line-height:1.5;">', html, flags=re.I)
    html = re.sub(r'<table(?![^>]*style=)>',
        '<table style="width:100%;border-collapse:collapse;margin:18px 0;font-size:14px;">',
        html, flags=re.I)
    html = re.sub(r'<th(?![^>]*style=)>',
        f'<th style="border:1px solid #dde3ee;padding:10px;text-align:center;'
        f'background:{NAVY};color:#fff;">', html, flags=re.I)
    html = re.sub(r'<td(?![^>]*style=)>',
        '<td style="border:1px solid #dde3ee;padding:10px;">', html, flags=re.I)
    html = re.sub(r'<p(?![^>]*style=)>(.*?)</p>',
        lambda m: (f'<p style="background:{LEAD_BG};border-left:5px solid {BLUE};'
                   f'padding:14px 18px;border-radius:0 8px 8px 0;font-size:15.5px;'
                   f'margin:16px 0;">{m.group(1)}</p>'),
        html, count=1, flags=re.I | re.S)
    html = re.sub(r'<p(?![^>]*style=)>(\s*<strong>【結論】.*?</strong>\s*)</p>',
        lambda m: (f'<p style="background:#fff8e6;border-left:5px solid #f4a261;'
                   f'padding:12px 16px;margin:14px 0;border-radius:0 6px 6px 0;">'
                   f'{m.group(1)}</p>'),
        html, flags=re.I | re.S)
    return html


def make_article(kw):
    http_client = httpx.Client(verify=_SSL_VERIFY, timeout=150.0)  # 300→150（リトライ総和をworkflow timeout-minutes:20内に収める・programming/hp-chiba横展開）
    client = anthropic.Anthropic(api_key=CLAUDE_API_KEY, http_client=http_client)
    year = datetime.now().year
    t = f"あなたはFX・株式投資・証券口座に精通したSEOとアフィリエイト収益化のプロライターです。\n"
    t += f"現在の年は{year}年です。タイトルや本文に年を記載する場合は必ず{year}年と書いてください。\n"
    t += f"以下のテーマで検索上位（1ページ目）を本気で狙う、網羅性の高いHTML形式の記事を書いてください。\n"
    t += f"テーマ：{kw}\n\n"
    t += "【最重要・文字数と網羅性】\n"
    t += "・本文は4000〜5000字以上（HTMLタグを除いた実テキストで）。薄い一般論は禁止。\n"
    t += "・読者の疑問を残さない網羅性を最優先。各見出しを具体例・数字・手順で深く掘り下げる。\n"
    t += "・抽象論を避け、具体的なサービス名・数値（スプレッド/手数料/最低入金額等）・手順・体験的視点を必ず入れる。\n\n"
    t += "【SEOルール】\n"
    t += "・タイトルにキーワードを含め、数字や「比較」「おすすめ」「選び方」を入れてクリック率を上げる\n"
    t += "・h2見出しは6つ以上。各h2の配下にh3を2つ以上置き、階層的に構成する\n"
    t += "・最初の100字以内にキーワードを入れてリード文を書く\n"
    t += "・リード文の直後に『結論先出し』ブロックを置き、忙しい読者向けに要点を3行で先に提示する\n\n"
    t += "・各h2見出しの直後に、その見出しが投げかける問いへ40字前後で即答する一文を「<p><strong>【結論】（40字前後で要点）</strong></p>」の形で必ず置き、その後にh3で詳しく展開する（AI検索・AI Overviewに引用されやすくするため）\n\n"
    t += f"・記事中の重要な数値やデータには、その直後に「（出典：◯◯公式・{year}年時点）」のように出典を簡潔に添える（信頼性とAI検索での引用のため）\n\n"
    t += "【E-E-A-T（専門性・信頼性）】\n"
    t += "・公式情報や具体的な事実に基づいて書き、根拠のない断定や誇大表現は避ける\n"
    t += "・メリットだけでなくデメリット・注意点も正直に書く（中立性で信頼を得る）\n"
    t += "・初心者がつまずくポイントを先回りして補足する\n\n"
    t += "【収益強化ルール】\n"
    t += "・FX口座・証券口座のメリット・デメリットを正直に書いて信頼性を高める\n"
    t += "・「こんな人におすすめ」「こんな人には向かない」を明確に書く\n"
    t += "・無料口座開設を促すCTA文を各サービス紹介の後に入れる\n"
    t += "・スプレッド・手数料・取扱通貨ペア・ツールの使いやすさを具体的な数字・事実で書く\n\n"
    t += "【構成】\n"
    t += "<h1>【数字・年入り・クリックされやすいタイトル】</h1>\n"
    t += "<p>リード文（読者の投資の悩みに共感し、この記事で解決できると伝える）</p>\n"
    t += "<div>【結論先出し】まず結論として要点を3行で（h2は使わず太字段落でコンパクトに）</div>\n"
    t += "<h2>そもそも【テーマ】とは？基礎と仕組み</h2>（h3で用語・背景を分解）\n"
    t += "<h2>【キーワード】の選び方・比較ポイント</h2>（h3で判断軸を複数）\n"
    t += "<h2>おすすめFX・証券口座 比較表</h2>（tableで横断比較）\n"
    t += "AFFILIATE_LINK\n"
    t += "<h2>各サービスの詳細レビュー</h2>（h3でサービスごとに長所短所）\n"
    t += "<h2>FX・投資の始め方・活用術</h2>（h3で手順をステップ化）\n"
    t += "<h2>初心者が失敗しないための注意点</h2>（h3でリスク・対策）\n"
    t += "<h2>よくある質問（FAQ）</h2>（質問5つ以上）\n"
    t += "<h2>まとめ</h2>\n\n"
    t += "比較表は必ずtableタグで作成し、スプレッド・手数料・最低入金額・特徴など複数項目で比較すること。\n"
    t += "FAQは質問を5つ以上にし、本文のFAQに加えてschema.orgのFAQPage構造化データ（JSON-LD、<script type=\"application/ld+json\">）も必ず付与すること。\n"
    t += "全体をHTML形式で出力し、前置きやコードブロック記号（```）は付けず、<h1>から本文のみを返すこと。"

    def _call_claude():
        msg = client.messages.create(
            model="claude-opus-4-7",
            max_tokens=16000,
            messages=[{"role": "user", "content": t}],
        )
        return msg.content[0].text

    article = retry(_call_claude, label="Claude API", attempts=3, wait=30)
    # 本文レイアウト装飾（視認性向上・フォールバック付き＝失敗しても素のHTMLで投稿継続）
    try:
        article = style_article_html(article)
    except Exception as e:
        print(f"[WARN] 本文レイアウト装飾に失敗（素のHTMLで続行）: {e}")
    validate_article(article, min_chars=3500)
    aff_html_1 = make_affiliate_html(kw)
    aff_html_2 = make_affiliate_html(kw)
    if "AFFILIATE_LINK" in article:
        article = article.replace("AFFILIATE_LINK", aff_html_1, 1)
    if "</h2>" in article:
        parts = article.rsplit("</h2>", 1)
        article = parts[0] + "</h2>" + aff_html_2 + parts[1] if len(parts) == 2 else article
    if aff_html_1 not in article:
        article = article + aff_html_1
    # 不動産投資LP誘導バナーを記事末尾に追加
    lp_banner = '''
<div style="background:#0f2a1a;border:2px solid #c8a84b;border-radius:8px;padding:24px;margin:40px 0;text-align:center;">
  <p style="font-size:13px;color:#c8a84b;font-weight:bold;letter-spacing:2px;margin-bottom:8px">▼ 不動産投資で資産形成を始めたい方へ</p>
  <p style="font-size:13px;color:#aaa;margin-bottom:16px">厳選7社から無料で相談・資料請求できます。相談料0円・勧誘なし。</p>
  <a href="https://toushi-kenja.com/lp/" style="display:inline-block;background:#c8a84b;color:#000;padding:14px 32px;border-radius:4px;font-weight:bold;font-size:15px;text-decoration:none;">不動産投資 無料相談はこちら →</a>
</div>
'''
    article = article + lp_banner
    # KDP書籍誘導バナーを記事末尾に追加（マルヒデ収益化現状マップ準拠）
    kdp_banner = '''
<!-- KDP_BOOK_BANNER_v1 -->
<div style="background:#0a1a4a;border:2px solid #d4af37;border-radius:8px;padding:28px;margin:40px 0;text-align:center;">
  <p style="font-size:13px;color:#d4af37;font-weight:bold;letter-spacing:2px;margin:0 0 12px 0">📚 著者の体験記 — Amazon Kindle 発売中</p>
  <p style="font-size:22px;color:#fff;font-weight:bold;margin:8px 0 4px;line-height:1.4">生成AIが人生を変えた。</p>
  <p style="font-size:13px;color:#bbb;margin:0 0 16px;line-height:1.6">中卒・借金・うつ病「平成最後の愚か者」が<br>AIと組んで1週間で人生を変えた全記録</p>
  <p style="font-size:13px;color:#d4af37;margin:0 0 18px">¥499（Kindle Unlimited会員は無料で読み放題）</p>
  <a href="https://www.amazon.co.jp/dp/B0H29VZJVG" target="_blank" rel="nofollow" style="display:inline-block;background:#d4af37;color:#0a1a4a;padding:14px 36px;border-radius:4px;font-weight:bold;font-size:15px;text-decoration:none;">▶ Amazonで読む</a>
  <p style="font-size:11px;color:#888;margin:14px 0 0">著者：まじこ（マルヒデ代表）</p>
</div>
'''
    # LINE友だち追加CTA（リードマグネット・owned audience獲得）
    article = article + '<div style="background:#06C755;border-radius:10px;padding:24px;margin:32px 0;text-align:center;"><p style="color:#fff;font-size:18px;font-weight:bold;margin:0 0 6px;">📩 証券口座選びで失敗しないために</p><p style="color:#eafff2;font-size:14px;margin:0 0 16px;line-height:1.6;">LINE友だち追加で「初心者の証券口座選び 失敗しない7項目シート」を無料プレゼント</p><a href="https://lin.ee/5YoDT4r" target="_blank" rel="nofollow noopener" style="display:inline-block;background:#fff;color:#06C755;font-weight:bold;padding:12px 32px;border-radius:6px;text-decoration:none;font-size:15px;">＋ 友だち追加で受け取る</a></div>'
    article = article + kdp_banner
    # この記事を書いた人（著者ページ導線）
    article = article + make_author_byline()
    # マルヒデ系列サイトへの相互送客バナー
    article = article + make_cross_site_html()
    # 運営者X（@ore_chusotsu）フォロー誘導（さりげなく記事末尾）
    article = article + '<p style="text-align:center; font-size:0.85em; color:#777; margin-top:1em;">📱 運営の裏側・最新情報はXで発信中 → <a href="https://x.com/ore_chusotsu" target="_blank" rel="nofollow noopener">@ore_chusotsu</a></p>'
    return article


def get_title(html):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.IGNORECASE | re.DOTALL)
    if m:
        return re.sub(r"<[^>]+>", "", m.group(1)).strip()
    return "FX・証券口座おすすめ記事"


def get_categories(kw):
    fx_keywords = ["FX", "外為", "スワップ", "スプレッド", "EA", "スキャルピング", "ドル円"]
    stock_keywords = ["証券", "株", "NISA", "iDeCo", "ETF", "投資信託", "IPO", "配当"]
    how_keywords = ["始め方", "やり方", "方法", "コツ", "手順", "仕組み"]
    categories = []
    if any(k in kw for k in fx_keywords):
        categories.append("FX口座比較")
    if any(k in kw for k in stock_keywords):
        categories.append("証券口座比較")
    if any(k in kw for k in how_keywords):
        categories.append("投資ノウハウ")
    if not categories:
        categories = ["投資ノウハウ"]
    return categories


def post(title, content, kw):
    try:
        context = ssl.create_default_context()
        if not _SSL_VERIFY:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        server = xmlrpc.client.ServerProxy(WP_URL + "/xmlrpc.php", context=context)

        thumbnail_id = None
        try:
            print("アイキャッチ画像を生成中...")
            image_bytes = generate_eyecatch(title, kw)
            filename = f"eyecatch_{int(time.time())}.webp"  # ASCII-only
            thumbnail_id = upload_media_xmlrpc(server, image_bytes, filename)
        except Exception as e:
            print("アイキャッチ生成エラー（投稿は続行）:", str(e))

        fix_missed_posts(server)
        target = get_publish_datetime_safe(server)
        post_date = xmlrpc.client.DateTime(target.strftime("%Y%m%dT%H:%M:%S"))
        print(f"予約投稿時刻（JST）: {target.strftime('%Y-%m-%d %H:%M')}")

        # 内部リンク（関連記事）と構造化データを付与
        content = content + make_related_html(server, current_title=title)
        content = content + make_jsonld(title, kw)

        post_data = {
            'post_title': title,
            'post_content': content,
            'post_status': 'future',
            'post_date': post_date,
            'post_type': 'post',
            'terms_names': {'category': get_categories(kw)},
        }
        if thumbnail_id:
            post_data['post_thumbnail'] = int(thumbnail_id)

        result = retry(
            lambda: server.wp.newPost(0, WP_USERNAME, WP_APP_PASSWORD, post_data),
            label="WordPress投稿", attempts=3, wait=15
        )
        print("投稿成功！投稿ID:", result)
    except Exception as e:
        print("Error:", str(e))
        raise


def main():
    start = datetime.now(JST)
    print(f"[START] {start.strftime('%Y-%m-%d %H:%M:%S JST')}")
    check_env(["CLAUDE_API_KEY", "TOUSHI_WP_USERNAME", "TOUSHI_WP_APP_PASSWORD"])
    kw = choose_keyword()
    if kw is None:
        print(f"[END] {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')} 重複回避のためスキップ（投稿なし）")
        return
    print("キーワード:", kw)
    print("記事を生成中... (1〜2分かかります)")
    html = make_article(kw)
    title = get_title(html)
    print("タイトル:", title)
    if _title_already_known(title):
        print(f"[SKIP-DUP] 生成タイトルが既存記事と完全一致するため投稿を中止します: {title}")
        print(f"[END] {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')} 重複回避のためスキップ（投稿なし）")
        return
    print("WordPressに投稿中...")
    post(title, html, kw)
    end = datetime.now(JST)
    print(f"[END] {end.strftime('%Y-%m-%d %H:%M:%S JST')} (所要時間: {int((end-start).total_seconds())}秒)")


if __name__ == "__main__":
    main()
