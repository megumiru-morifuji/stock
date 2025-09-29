from flask import Flask, jsonify, request, redirect, session, url_for
import requests
import xml.etree.ElementTree as ET
import os
import json
import base64
from datetime import datetime, timedelta
import secrets
import threading
import time
import hashlib
import schedule
from pathlib import Path
from dotenv import load_dotenv
import urllib.parse

# .envファイルのパスを明示的に指定
env_path = Path('/home/megumirunipou/flask-ebay') / '.env'
load_dotenv(dotenv_path=env_path)

app = Flask(__name__)
app.secret_key = secrets.token_hex(16)

# 環境変数設定
USE_MOCK_DATA = os.getenv('USE_MOCK_DATA', 'true').lower() == 'true'
EBAY_APP_ID = os.getenv('EBAY_APP_ID')
EBAY_CERT_ID = os.getenv('EBAY_CERT_ID')
EBAY_DEV_ID = os.getenv('EBAY_DEV_ID')
EBAY_CLIENT_SECRET = os.getenv('EBAY_CLIENT_SECRET')
EBAY_SITE_ID = os.getenv('EBAY_SITE_ID', '0')
EBAY_RU_NAME = os.getenv('EBAY_RU_NAME')

print(f"EBAY_RU_NAME: {EBAY_RU_NAME}")

# Google Apps Script Webhook URL
GAS_WEBHOOK_URL = os.getenv('GAS_WEBHOOK_URL')

# eBay API設定
EBAY_TRADING_URL = 'https://api.ebay.com/ws/api.dll'
EBAY_OAUTH_URL = 'https://api.ebay.com/identity/v1/oauth2/token'
EBAY_AUTH_URL = 'https://auth.ebay.com/oauth2/authorize'
EBAY_API_VERSION = '1299'

# トークンストレージファイル
TOKEN_FILE = Path('/home/megumirunipou/flask-ebay') / 'ebay_tokens.json'

# トークン管理
TOKEN_STORAGE = {
    'access_token': None,
    'refresh_token': None,
    'expires_at': None,
    'token_type': None  # 'user' or 'application'
}

# 処理済み販売記録（重複防止用）
PROCESSED_SALES = {}
CLEANUP_HOURS = 24

# モック売上データ（テスト用）
MOCK_RECENT_SALES = [
    {
        "ebay_item_id": "334567890123",
        "sku": "SNS-BAM-PAP-FRU-38CM-001",
        "title": "扇子 紙扇子 竹フレーム 昭和レトロ 果物 和風",
        "quantity_sold": 1,
        "sale_price": 25.50,
        "currency": "USD",
        "sale_date": "2025-01-15T10:30:00Z",
        "buyer_username": "buyer123",
        "order_id": "12-09876-54321",
        "transaction_id": "TXN-123456789"
    },
    {
        "ebay_item_id": "334567890124",
        "sku": "SNS-BAM-PAP-FROW-32CM-002",
        "title": "扇子 和扇子 和装小物 黒色 紫の花模様 昭和レトロ",
        "quantity_sold": 2,
        "sale_price": 30.00,
        "currency": "USD",
        "sale_date": "2025-01-15T11:15:00Z",
        "buyer_username": "buyer456",
        "order_id": "12-09876-54322",
        "transaction_id": "TXN-123456790"
    }
]

class EbayOAuthManager:
    """eBay OAuth管理（User Token + Refresh Token対応）"""

    @staticmethod
    def load_tokens_from_file():
        """ファイルからトークンを読み込み"""
        if TOKEN_FILE.exists():
            try:
                with open(TOKEN_FILE, 'r') as f:
                    data = json.load(f)
                    TOKEN_STORAGE['access_token'] = data.get('access_token')
                    TOKEN_STORAGE['refresh_token'] = data.get('refresh_token')
                    TOKEN_STORAGE['token_type'] = data.get('token_type')

                    expires_at_str = data.get('expires_at')
                    if expires_at_str:
                        TOKEN_STORAGE['expires_at'] = datetime.fromisoformat(expires_at_str)

                    print("✅ トークンをファイルから読み込みました")
                    return True
            except Exception as e:
                print(f"トークン読み込みエラー: {e}")
                return False
        return False

    @staticmethod
    def save_tokens_to_file():
        """トークンをファイルに保存"""
        try:
            data = {
                'access_token': TOKEN_STORAGE.get('access_token'),
                'refresh_token': TOKEN_STORAGE.get('refresh_token'),
                'token_type': TOKEN_STORAGE.get('token_type'),
                'expires_at': TOKEN_STORAGE.get('expires_at').isoformat() if TOKEN_STORAGE.get('expires_at') else None,
                'saved_at': datetime.now().isoformat()
            }

            with open(TOKEN_FILE, 'w') as f:
                json.dump(data, f, indent=2)

            print("✅ トークンをファイルに保存しました")
            return True
        except Exception as e:
            print(f"トークン保存エラー: {e}")
            return False

    @staticmethod
    def get_authorization_url():
        """OAuth認証URLを生成"""
        if not EBAY_APP_ID or not EBAY_RU_NAME:
            return None, "eBay認証情報が不足"

        # Trading API用のスコープ
        scopes = [
            'https://api.ebay.com/oauth/api_scope',
            'https://api.ebay.com/oauth/api_scope/sell.inventory'
        ]

        scope_string = ' '.join(scopes)

        params = {
            'client_id': EBAY_APP_ID,
            'response_type': 'code',
            'redirect_uri': EBAY_RU_NAME,
            'scope': scope_string,
            'state': secrets.token_urlsafe(16)
        }

        session['oauth_state'] = params['state']

        auth_url = f"{EBAY_AUTH_URL}?{urllib.parse.urlencode(params)}"
        return auth_url, None

    @staticmethod
    def exchange_code_for_token(auth_code):
        """認証コードをUser Tokenに交換"""
        if not all([EBAY_APP_ID, EBAY_CLIENT_SECRET, EBAY_RU_NAME]):
            return None, "eBay認証情報が不足"

        credentials = base64.b64encode(f"{EBAY_APP_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Authorization': f'Basic {credentials}'
        }

        data = {
            'grant_type': 'authorization_code',
            'code': auth_code,
            'redirect_uri': EBAY_RU_NAME
        }

        try:
            response = requests.post(EBAY_OAUTH_URL, headers=headers, data=data, timeout=60)
            response.raise_for_status()

            token_data = response.json()
            access_token = token_data.get('access_token')
            refresh_token = token_data.get('refresh_token')
            expires_in = token_data.get('expires_in', 7200)

            TOKEN_STORAGE['access_token'] = access_token
            TOKEN_STORAGE['refresh_token'] = refresh_token
            TOKEN_STORAGE['expires_at'] = datetime.now() + timedelta(seconds=expires_in - 300)
            TOKEN_STORAGE['token_type'] = 'user'

            # ファイルに保存
            EbayOAuthManager.save_tokens_to_file()

            print(f"✅ User Token取得成功: {datetime.now()}")
            print(f"   Refresh Token: {'あり' if refresh_token else 'なし'}")
            return access_token, None

        except Exception as e:
            print(f"トークン交換エラー: {e}")
            return None, str(e)

    @staticmethod
    def refresh_access_token():
        """Refresh Tokenを使用してAccess Tokenを更新"""
        refresh_token = TOKEN_STORAGE.get('refresh_token')

        if not refresh_token:
            print("❌ Refresh Tokenがありません")
            return None, "Refresh Tokenなし"

        if not all([EBAY_APP_ID, EBAY_CLIENT_SECRET]):
            return None, "eBay認証情報が不足"

        credentials = base64.b64encode(f"{EBAY_APP_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Authorization': f'Basic {credentials}'
        }

        data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_token,
            'scope': 'https://api.ebay.com/oauth/api_scope https://api.ebay.com/oauth/api_scope/sell.inventory'
        }

        try:
            response = requests.post(EBAY_OAUTH_URL, headers=headers, data=data, timeout=30)
            response.raise_for_status()

            token_data = response.json()
            access_token = token_data.get('access_token')
            expires_in = token_data.get('expires_in', 7200)

            TOKEN_STORAGE['access_token'] = access_token
            TOKEN_STORAGE['expires_at'] = datetime.now() + timedelta(seconds=expires_in - 300)

            # ファイルに保存
            EbayOAuthManager.save_tokens_to_file()

            print(f"✅ トークンリフレッシュ成功: {datetime.now()}")
            return access_token, None

        except Exception as e:
            print(f"トークンリフレッシュエラー: {e}")
            return None, str(e)

    @staticmethod
    def ensure_valid_token():
        """有効なトークンを確保（自動リフレッシュ）"""
        # トークンが存在しない場合
        if not TOKEN_STORAGE.get('access_token'):
            print("⚠️ トークンが存在しません。OAuth認証が必要です")
            return False, "OAuth認証が必要"

        # トークンの有効期限チェック
        if TOKEN_STORAGE.get('expires_at') and datetime.now() >= TOKEN_STORAGE['expires_at']:
            print("🔄 トークンの有効期限切れ。リフレッシュします...")
            token, error = EbayOAuthManager.refresh_access_token()

            if not token:
                print("❌ リフレッシュ失敗。再認証が必要です")
                return False, "再認証が必要"

        return True, None

class EbayTradingAPI:
    """eBay Trading API呼び出し"""

    @staticmethod
    def get_recent_sales(minutes_back=5):
        """最近の売上を取得（指定分数以内）"""
        if USE_MOCK_DATA:
            return MOCK_RECENT_SALES, None

        # 有効なトークン確保
        success, error = EbayOAuthManager.ensure_valid_token()
        if not success:
            return [], f"認証エラー: {error}"

        # 時間範囲計算
        end_time = datetime.now()
        start_time = end_time - timedelta(minutes=minutes_back)

        xml_request = f'''<?xml version="1.0" encoding="utf-8"?>
        <GetOrdersRequest xmlns="urn:ebay:apis:eBLBaseComponents">
            <RequesterCredentials>
                <eBayAuthToken>{TOKEN_STORAGE.get('access_token', '')}</eBayAuthToken>
            </RequesterCredentials>
            <CreateTimeFrom>{start_time.isoformat()}Z</CreateTimeFrom>
            <CreateTimeTo>{end_time.isoformat()}Z</CreateTimeTo>
            <OrderRole>Seller</OrderRole>
            <OrderStatus>Completed</OrderStatus>
            <Pagination>
                <EntriesPerPage>100</EntriesPerPage>
                <PageNumber>1</PageNumber>
            </Pagination>
            <DetailLevel>ReturnAll</DetailLevel>
        </GetOrdersRequest>'''

        headers = {
            'X-EBAY-API-COMPATIBILITY-LEVEL': EBAY_API_VERSION,
            'X-EBAY-API-CALL-NAME': 'GetOrders',
            'X-EBAY-API-SITEID': EBAY_SITE_ID,
            'Content-Type': 'text/xml'
        }

        try:
            response = requests.post(EBAY_TRADING_URL, data=xml_request, headers=headers, timeout=30)
            response.raise_for_status()

            # XMLパース
            root = ET.fromstring(response.text)
            ns = {'ns': 'urn:ebay:apis:eBLBaseComponents'}

            # エラーチェック
            ack = root.find('ns:Ack', ns)
            if ack is not None and ack.text != 'Success':
                errors = root.findall('.//ns:Errors', ns)
                error_msgs = [e.find('ns:LongMessage', ns).text for e in errors if e.find('ns:LongMessage', ns) is not None]
                return [], f"API エラー: {', '.join(error_msgs)}"

            # 売上データ抽出
            sales = []
            orders = root.findall('.//ns:Order', ns)

            for order in orders:
                order_id = order.find('ns:OrderID', ns)
                transactions = order.findall('.//ns:Transaction', ns)

                for trans in transactions:
                    item = trans.find('ns:Item', ns)
                    if item is None:
                        continue

                    sale_data = {
                        "ebay_item_id": item.find('ns:ItemID', ns).text if item.find('ns:ItemID', ns) is not None else "",
                        "sku": item.find('ns:SKU', ns).text if item.find('ns:SKU', ns) is not None else "",
                        "title": item.find('ns:Title', ns).text if item.find('ns:Title', ns) is not None else "",
                        "quantity_sold": int(trans.find('ns:QuantityPurchased', ns).text) if trans.find('ns:QuantityPurchased', ns) is not None else 1,
                        "sale_price": float(trans.find('.//ns:TransactionPrice', ns).text) if trans.find('.//ns:TransactionPrice', ns) is not None else 0.0,
                        "currency": "USD",
                        "sale_date": trans.find('ns:CreatedDate', ns).text if trans.find('ns:CreatedDate', ns) is not None else "",
                        "buyer_username": order.find('.//ns:BuyerUserID', ns).text if order.find('.//ns:BuyerUserID', ns) is not None else "",
                        "order_id": order_id.text if order_id is not None else "",
                        "transaction_id": trans.find('ns:TransactionID', ns).text if trans.find('ns:TransactionID', ns) is not None else ""
                    }
                    sales.append(sale_data)

            return sales, None

        except Exception as e:
            return [], f"API呼び出しエラー: {str(e)}"

class InventoryManager:
    """在庫管理システム"""

    @staticmethod
    def generate_sale_record_id(sale_data):
        """売上レコードの一意ID生成"""
        unique_string = f"{sale_data['ebay_item_id']}_{sale_data['transaction_id']}_{sale_data['quantity_sold']}_{sale_data['sale_date']}"
        return hashlib.md5(unique_string.encode()).hexdigest()

    @staticmethod
    def is_already_processed(sale_record_id):
        """既に処理済みかチェック"""
        if sale_record_id in PROCESSED_SALES:
            record_time = PROCESSED_SALES[sale_record_id]
            if datetime.now() - record_time < timedelta(hours=CLEANUP_HOURS):
                return True
            else:
                del PROCESSED_SALES[sale_record_id]
        return False

    @staticmethod
    def mark_as_processed(sale_record_id):
        """処理済みとしてマーク"""
        PROCESSED_SALES[sale_record_id] = datetime.now()

    @staticmethod
    def send_to_gas(sales_data):
        """GASに売上データを送信して在庫減算"""
        if not GAS_WEBHOOK_URL:
            print("GAS WebhookURLが設定されていません")
            return False, "GAS URL未設定"

        gas_payload = {
            "action": "update_inventory",
            "timestamp": datetime.now().isoformat(),
            "sales": []
        }

        for sale in sales_data:
            gas_payload["sales"].append({
                "sku": sale["sku"],
                "quantity_to_reduce": sale["quantity_sold"],
                "ebay_item_id": sale["ebay_item_id"],
                "sale_price": sale["sale_price"],
                "sale_date": sale["sale_date"],
                "order_id": sale.get("order_id", ""),
                "buyer": sale.get("buyer_username", "")
            })

        try:
            headers = {
                'Content-Type': 'application/json',
                'User-Agent': 'eBayInventoryBot/1.0'
            }

            response = requests.post(GAS_WEBHOOK_URL, json=gas_payload, headers=headers, timeout=30)
            response.raise_for_status()

            result = response.json()
            print(f"✅ GAS送信成功: {len(sales_data)}件の在庫更新")
            return True, result

        except Exception as e:
            print(f"❌ GAS送信エラー: {e}")
            return False, str(e)

    @staticmethod
    def process_recent_sales():
        """最近の売上を処理して在庫更新"""
        print(f"\n=== 在庫更新処理開始: {datetime.now()} ===")

        sales, error = EbayTradingAPI.get_recent_sales(minutes_back=5)

        if error:
            print(f"❌ 売上取得エラー: {error}")
            return {"status": "error", "message": error}

        if not sales:
            print("新しい売上はありません")
            return {"status": "success", "message": "新しい売上なし", "processed": 0}

        new_sales = []
        for sale in sales:
            sale_record_id = InventoryManager.generate_sale_record_id(sale)

            if not InventoryManager.is_already_processed(sale_record_id):
                new_sales.append(sale)
                InventoryManager.mark_as_processed(sale_record_id)
            else:
                print(f"既に処理済み: {sale.get('sku', 'N/A')}")

        if not new_sales:
            print("全ての売上が処理済みです")
            return {"status": "success", "message": "全て処理済み", "processed": 0}

        success, result = InventoryManager.send_to_gas(new_sales)

        if success:
            print(f"✅ 在庫更新完了: {len(new_sales)}件")
            return {
                "status": "success",
                "message": f"{len(new_sales)}件の在庫を更新しました",
                "processed": len(new_sales),
                "sales": new_sales,
                "gas_response": result
            }
        else:
            return {"status": "error", "message": f"在庫更新失敗: {result}", "processed": 0}

# ===== Flask ルート定義 =====

@app.route('/')
def home():
    """ホームページ"""
    is_authenticated = TOKEN_STORAGE.get('access_token') is not None
    token_type = TOKEN_STORAGE.get('token_type', 'なし')
    expires_at = TOKEN_STORAGE.get('expires_at')

    return jsonify({
        "message": "eBay-GAS在庫自動減算システム",
        "version": "2.0 (OAuth対応)",
        "data_source": "mock" if USE_MOCK_DATA else "ebay_api",
        "authentication": {
            "authenticated": is_authenticated,
            "token_type": token_type,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "oauth_url": url_for('start_oauth', _external=True) if not is_authenticated else None
        },
        "endpoints": {
            "/oauth/start": "GET - OAuth認証開始",
            "/oauth/callback": "GET - OAuth コールバック",
            "/api/check-sales": "GET - 手動で売上チェック",
            "/api/inventory/status": "GET - 在庫管理ステータス",
            "/api/token/refresh": "POST - トークンを手動リフレッシュ"
        }
    })

@app.route('/oauth/start')
def start_oauth():
    """OAuth認証開始"""
    auth_url, error = EbayOAuthManager.get_authorization_url()

    if error:
        return jsonify({"error": error}), 400

    return redirect(auth_url)

@app.route('/oauth/callback')
def oauth_callback():
    """OAuth コールバック"""
    # エラーチェック
    if 'error' in request.args:
        return jsonify({
            "status": "error",
            "error": request.args.get('error'),
            "error_description": request.args.get('error_description')
        }), 400

    # 認証コード取得
    auth_code = request.args.get('code')
    state = request.args.get('state')

    if not auth_code:
        return jsonify({"error": "認証コードがありません"}), 400

    # State検証
    if state != session.get('oauth_state'):
        return jsonify({"error": "State検証失敗"}), 400

    # トークン取得
    token, error = EbayOAuthManager.exchange_code_for_token(auth_code)

    if error:
        return jsonify({"error": f"トークン取得失敗: {error}"}), 400

    return jsonify({
        "status": "success",
        "message": "OAuth認証成功!",
        "token_type": "user",
        "expires_at": TOKEN_STORAGE.get('expires_at').isoformat() if TOKEN_STORAGE.get('expires_at') else None
    })

@app.route('/api/token/refresh', methods=['POST'])
def refresh_token_manually():
    """トークンを手動リフレッシュ"""
    token, error = EbayOAuthManager.refresh_access_token()

    if error:
        return jsonify({"status": "error", "error": error}), 400

    return jsonify({
        "status": "success",
        "message": "トークンリフレッシュ成功",
        "expires_at": TOKEN_STORAGE.get('expires_at').isoformat() if TOKEN_STORAGE.get('expires_at') else None
    })

@app.route('/api/check-sales')
def check_sales_manually():
    """手動で売上をチェックして在庫更新"""
    result = InventoryManager.process_recent_sales()
    status_code = 200 if result["status"] == "success" else 400
    return jsonify(result), status_code

@app.route('/api/inventory/status')
def inventory_status():
    """在庫管理システムのステータス"""
    return jsonify({
        "status": "active",
        "data_source": "mock" if USE_MOCK_DATA else "ebay_api",
        "gas_webhook_configured": bool(GAS_WEBHOOK_URL),
        "processed_records_count": len(PROCESSED_SALES),
        "authentication": {
            "authenticated": bool(TOKEN_STORAGE.get('access_token')),
            "token_type": TOKEN_STORAGE.get('token_type'),
            "token_expires": TOKEN_STORAGE.get('expires_at').isoformat() if TOKEN_STORAGE.get('expires_at') else None,
            "has_refresh_token": bool(TOKEN_STORAGE.get('refresh_token'))
        },
        "timestamp": datetime.now().isoformat()
    })

@app.route('/api/processed-sales')
def get_processed_sales():
    """処理済み売上記録一覧"""
    processed_list = []
    for record_id, timestamp in PROCESSED_SALES.items():
        processed_list.append({
            "record_id": record_id,
            "processed_at": timestamp.isoformat(),
            "hours_ago": round((datetime.now() - timestamp).total_seconds() / 3600, 1)
        })

    processed_list.sort(key=lambda x: x["processed_at"], reverse=True)

    return jsonify({
        "status": "success",
        "total_processed": len(processed_list),
        "records": processed_list
    })

@app.route('/admin/clear-processed', methods=['POST'])
def clear_processed_records():
    """処理済み記録を手動クリア"""
    global PROCESSED_SALES
    count = len(PROCESSED_SALES)
    PROCESSED_SALES.clear()

    return jsonify({
        "status": "success",
        "message": f"{count}件の処理済み記録をクリアしました",
        "cleared_count": count
    })

@app.route('/admin/test-gas', methods=['POST'])
def test_gas_connection():
    """GAS接続テスト"""
    test_data = [{
        "sku": "TEST-SKU-001",
        "quantity_sold": 1,
        "ebay_item_id": "TEST123456",
        "sale_price": 25.00,
        "sale_date": datetime.now().isoformat(),
        "order_id": "TEST-ORDER-001",
        "buyer_username": "test_buyer"
    }]

    success, result = InventoryManager.send_to_gas(test_data)

    return jsonify({
        "status": "success" if success else "error",
        "gas_response": result,
        "test_completed_at": datetime.now().isoformat()
    })

# スケジューラー設定
def setup_scheduler():
    """2分間隔の自動処理スケジューラー"""
    schedule.every(2).minutes.do(InventoryManager.process_recent_sales)

    def scheduler_thread():
        while True:
            schedule.run_pending()
            time.sleep(10)

    if not USE_MOCK_DATA:
        thread = threading.Thread(target=scheduler_thread, daemon=True)
        thread.start()
        print("✅ 自動在庫チェック開始（2分間隔）")

# アプリ初期化
def initialize_app():
    """アプリケーション初期化"""
    print("=" * 60)
    print("eBay-GAS在庫自動減算システム v2.0 (OAuth対応)")
    print("=" * 60)
    print(f"データソース: {'モック' if USE_MOCK_DATA else 'eBay本番API'}")
    print(f"GAS Webhook: {'設定済み' if GAS_WEBHOOK_URL else '未設定'}")

    # 保存されたトークンを読み込み
    if EbayOAuthManager.load_tokens_from_file():
        success, error = EbayOAuthManager.ensure_valid_token()
        if success:
            print("✅ 既存トークンを使用します")
        else:
            print(f"⚠️ {error}")
    else:
        print("⚠️ OAuth認証が必要です: /oauth/start にアクセスしてください")

    setup_scheduler()
    print("=" * 60)

if __name__ == '__main__':
    initialize_app()
    app.run(host='0.0.0.0', port=5000, debug=False)
