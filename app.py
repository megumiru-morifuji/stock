from flask import Flask, jsonify, request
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

print("EBAY_RU_NAMEｈ￥ｈ￥"+EBAY_RU_NAME)

# Google Apps Script Webhook URL
GAS_WEBHOOK_URL = "https://script.google.com/macros/s/AKfycbxwYFuJmPZRGIFEMbTurURJrevp6PzywCUevE-ZyTVuHaUI0meHYM6-YKk0Yo1BYXuPqg/exec"

# eBay API設定
EBAY_TRADING_URL = 'https://api.ebay.com/ws/api.dll'
EBAY_OAUTH_URL = 'https://api.ebay.com/identity/v1/oauth2/token'
EBAY_API_VERSION = '1299'

# トークン管理
TOKEN_STORAGE = {
    'access_token': None,
    'refresh_token': None,
    'expires_at': None,
    'user_token': None
}

# 処理済み販売記録（重複防止用）
PROCESSED_SALES = {}  # {sale_record_id: timestamp}
CLEANUP_HOURS = 24  # 24時間後に処理済み記録をクリア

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
    """eBay OAuth管理"""

    @staticmethod
    def get_application_token():
        """アプリケーショントークン取得"""
        if not EBAY_APP_ID or not EBAY_CLIENT_SECRET:
            return None, "eBay認証情報が不足"

        credentials = base64.b64encode(f"{EBAY_APP_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()

        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Authorization': f'Basic {credentials}'
        }

        data = {
            'grant_type': 'client_credentials',
            'scope': 'https://api.ebay.com/oauth/api_scope'
        }

        try:
            response = requests.post(EBAY_OAUTH_URL, headers=headers, data=data)
            response.raise_for_status()

            token_data = response.json()
            access_token = token_data.get('access_token')
            expires_in = token_data.get('expires_in', 7200)

            TOKEN_STORAGE['access_token'] = access_token
            TOKEN_STORAGE['expires_at'] = datetime.now() + timedelta(seconds=expires_in - 300)

            print(f"トークン取得成功: {datetime.now()}")
            return access_token, None

        except Exception as e:
            print(f"トークン取得エラー: {e}")
            return None, str(e)

    @staticmethod
    def ensure_valid_token():
        """有効なトークンを確保"""
        if not TOKEN_STORAGE.get('access_token') or \
           (TOKEN_STORAGE.get('expires_at') and datetime.now() >= TOKEN_STORAGE['expires_at']):
            token, error = EbayOAuthManager.get_application_token()
            return token is not None, error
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
                <eBayAuthToken>{TOKEN_STORAGE.get('user_token', '')}</eBayAuthToken>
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

            # XMLパース処理（実際の実装では詳細なパース処理が必要）
            root = ET.fromstring(response.text)

            # 簡略化されたレスポンス処理
            sales = []
            # 実際の処理では、XMLから売上データを抽出

            return sales, None

        except Exception as e:
            return [], f"API呼び出しエラー: {str(e)}"

class InventoryManager:
    """在庫管理システム"""

    @staticmethod
    def generate_sale_record_id(sale_data):
        """売上レコードの一意ID生成（重複防止用）"""
        unique_string = f"{sale_data['ebay_item_id']}_{sale_data['transaction_id']}_{sale_data['quantity_sold']}_{sale_data['sale_date']}"
        return hashlib.md5(unique_string.encode()).hexdigest()

    @staticmethod
    def is_already_processed(sale_record_id):
        """既に処理済みかチェック"""
        if sale_record_id in PROCESSED_SALES:
            # 記録時刻から24時間以内かチェック
            record_time = PROCESSED_SALES[sale_record_id]
            if datetime.now() - record_time < timedelta(hours=CLEANUP_HOURS):
                return True
            else:
                # 古い記録は削除
                del PROCESSED_SALES[sale_record_id]
        return False

    @staticmethod
    def mark_as_processed(sale_record_id):
        """処理済みとしてマーク"""
        PROCESSED_SALES[sale_record_id] = datetime.now()
        print(f"処理済みマーク: {sale_record_id}")

    @staticmethod
    def send_to_gas(sales_data):
        """GASに売上データを送信して在庫減算"""
        if not GAS_WEBHOOK_URL:
            print("GAS WebhookURLが設定されていません")
            return False, "GAS URL未設定"

        # GAS送信用データ形式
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

            response = requests.post(
                GAS_WEBHOOK_URL,
                json=gas_payload,
                headers=headers,
                timeout=30
            )
            response.raise_for_status()

            result = response.json()
            print(f"GAS送信成功: {len(sales_data)}件の在庫更新")
            return True, result

        except Exception as e:
            print(f"GAS送信エラー: {e}")
            return False, str(e)

    @staticmethod
    def process_recent_sales():
        """最近の売上を処理して在庫更新"""
        print(f"\n=== 在庫更新処理開始: {datetime.now()} ===")

        # 最近5分間の売上取得
        sales, error = EbayTradingAPI.get_recent_sales(minutes_back=5)

        if error:
            print(f"売上取得エラー: {error}")
            return {"status": "error", "message": error}

        if not sales:
            print("新しい売上はありません")
            return {"status": "success", "message": "新しい売上なし", "processed": 0}

        # 未処理の売上をフィルタリング
        new_sales = []
        for sale in sales:
            sale_record_id = InventoryManager.generate_sale_record_id(sale)

            if not InventoryManager.is_already_processed(sale_record_id):
                new_sales.append(sale)
                InventoryManager.mark_as_processed(sale_record_id)
            else:
                print(f"既に処理済み: {sale.get('sku', 'N/A')} - {sale_record_id[:8]}")

        if not new_sales:
            print("全ての売上が処理済みです")
            return {"status": "success", "message": "全て処理済み", "processed": 0}

        # GASに送信して在庫更新
        success, result = InventoryManager.send_to_gas(new_sales)

        if success:
            print(f"在庫更新完了: {len(new_sales)}件")
            return {
                "status": "success",
                "message": f"{len(new_sales)}件の在庫を更新しました",
                "processed": len(new_sales),
                "sales": new_sales,
                "gas_response": result
            }
        else:
            print(f"在庫更新失敗: {result}")
            return {
                "status": "error",
                "message": f"在庫更新失敗: {result}",
                "processed": 0
            }

# Flask ルート定義
@app.route('/')
def home():
    """ホームページ"""
    return jsonify({
        "message": "eBay-GAS在庫自動減算システム",
        "version": "1.0",
        "data_source": "mock" if USE_MOCK_DATA else "ebay_api",
        "features": [
            "2分間隔での自動在庫チェック",
            "重複処理防止機能",
            "GASとの自動連携",
            "リアルタイム在庫更新"
        ],
        "endpoints": {
            "/api/check-sales": "GET - 手動で売上チェック",
            "/api/inventory/status": "GET - 在庫管理ステータス",
            "/api/processed-sales": "GET - 処理済み売上一覧",
            "/admin/clear-processed": "POST - 処理済み記録クリア"
        },
        "auto_check": "2分間隔で自動実行中" if not USE_MOCK_DATA else "手動実行モード"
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
        "last_cleanup": "自動（24時間後）",
        "check_interval": "2分",
        "authentication": {
            "token_valid": bool(TOKEN_STORAGE.get('access_token')),
            "token_expires": TOKEN_STORAGE.get('expires_at').isoformat() if TOKEN_STORAGE.get('expires_at') else None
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

    # 時刻順でソート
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
    test_data = [
        {
            "sku": "TEST-SKU-001",
            "quantity_to_reduce": 1,
            "ebay_item_id": "TEST123456",
            "sale_price": 25.00,
            "sale_date": datetime.now().isoformat(),
            "order_id": "TEST-ORDER-001",
            "buyer": "test_buyer"
        }
    ]

    success, result = InventoryManager.send_to_gas([{
        "sku": "TEST-SKU-001",
        "quantity_sold": 1,
        "ebay_item_id": "TEST123456",
        "sale_price": 25.00,
        "sale_date": datetime.now().isoformat(),
        "order_id": "TEST-ORDER-001",
        "buyer_username": "test_buyer"
    }])

    return jsonify({
        "status": "success" if success else "error",
        "gas_response": result,
        "test_completed_at": datetime.now().isoformat()
    })

# 自動処理スケジューラー
def setup_scheduler():
    """2分間隔の自動処理スケジューラー設定"""
    schedule.every(2).minutes.do(InventoryManager.process_recent_sales)

    def scheduler_thread():
        while True:
            schedule.run_pending()
            time.sleep(10)  # 10秒ごとにスケジュールチェック

    if not USE_MOCK_DATA:  # 本番モードでのみ自動実行
        thread = threading.Thread(target=scheduler_thread, daemon=True)
        thread.start()
        print("自動在庫チェック開始（2分間隔）")

# 古い処理済み記録の定期クリーンアップ
def cleanup_old_records():
    """24時間以上古い処理済み記録をクリーンアップ"""
    current_time = datetime.now()
    to_remove = []

    for record_id, timestamp in PROCESSED_SALES.items():
        if current_time - timestamp > timedelta(hours=CLEANUP_HOURS):
            to_remove.append(record_id)

    for record_id in to_remove:
        del PROCESSED_SALES[record_id]

    if to_remove:
        print(f"古い処理済み記録を{len(to_remove)}件クリーンアップしました")

def setup_cleanup_scheduler():
    """クリーンアップスケジューラー設定"""
    schedule.every(6).hours.do(cleanup_old_records)

# アプリ初期化
def initialize_app():
    """アプリケーション初期化"""
    print("=" * 60)
    print("eBay-GAS在庫自動減算システム 起動中...")
    print("=" * 60)
    print(f"データソース: {'モック' if USE_MOCK_DATA else 'eBay本番API'}")
    print(f"GAS Webhook: {'設定済み' if GAS_WEBHOOK_URL else '未設定'}")
    print(f"自動チェック: {'ON (2分間隔)' if not USE_MOCK_DATA else 'OFF (手動モード)'}")

    # スケジューラー設定
    setup_scheduler()
    setup_cleanup_scheduler()

    # 初回トークン取得（本番モード）
    if not USE_MOCK_DATA:
        success, error = EbayOAuthManager.ensure_valid_token()
        if success:
            print("初回トークン取得成功")
        else:
            print(f"トークン取得失敗: {error}")

    print("システム準備完了")
    print("=" * 60)

# if __name__ == '__main__':
#     initialize_app()
#     app.run(host='0.0.0.0', port=5000, debug=False)
