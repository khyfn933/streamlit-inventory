import hmac
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date
from html import escape
from pathlib import Path

import streamlit as st


DB_PATH = Path(os.getenv("INVENTORY_DB_PATH", str(Path(__file__).with_name("inventory.db"))))
FIELDS = ("category", "name", "quantity", "servings", "expiry")
SORT_FIELDS = {"name": "商品名", "servings": "何食分", "expiry": "消費期限"}
SORT_ORDERS = {False: "昇順", True: "降順"}
SEARCH_KEY = "inventory_search"
VOICE_KEY = "inventory_voice_search"

voice_input = st.components.v2.component(
    "inventory_voice_input",
    html="""
        <button type="button">🎙 音声入力</button>
        <span role="status" aria-live="polite"></span>
    """,
    css="""
        button {
            min-height: 44px;
            padding: .45rem .85rem;
            color: var(--st-text-color);
            background: var(--st-secondary-background-color);
            border: 1px solid var(--st-border-color, #888);
            border-radius: .5rem;
            font: inherit;
            cursor: pointer;
        }
        button:disabled { opacity: .65; cursor: default; }
        span { margin-inline-start: .4rem; font-size: .85rem; }
    """,
    js="""
        export default function ({ parentElement, setTriggerValue }) {
            const button = parentElement.querySelector("button");
            const status = parentElement.querySelector("[role=status]");
            const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
            if (!window.isSecureContext || !SpeechRecognition) {
                button.disabled = true;
                status.textContent = !window.isSecureContext
                    ? "音声入力にはHTTPSまたはlocalhostでの接続が必要です。"
                    : "このブラウザでは手入力で検索できます。";
                return;
            }

            const recognition = new SpeechRecognition();
            recognition.lang = "ja-JP";
            recognition.continuous = false;
            recognition.interimResults = false;

            let listening = false;
            button.onclick = () => {
                button.disabled = true;
                status.textContent = "カテゴリまたは商品名を話してください。";
                try {
                    recognition.start();
                    listening = true;
                } catch {
                    button.disabled = false;
                    status.textContent = "音声入力を開始できませんでした。";
                }
            };
            recognition.onresult = (event) => {
                const transcript = event.results[event.resultIndex][0].transcript.trim();
                status.textContent = transcript ? "" : "聞き取れませんでした。";
                if (transcript) setTriggerValue("transcript", transcript);
            };
            recognition.onerror = ({ error }) => {
                if (error === "not-allowed" || error === "service-not-allowed") {
                    status.textContent = "マイクの使用を許可してください。";
                } else if (error === "no-speech") {
                    status.textContent = "聞き取れませんでした。もう一度お試しください。";
                } else {
                    status.textContent = "音声認識を利用できません。手入力で検索できます。";
                }
            };
            recognition.onend = () => {
                listening = false;
                button.disabled = false;
                if (status.textContent === "カテゴリまたは商品名を話してください。") {
                    status.textContent = "聞き取れませんでした。";
                }
            };
            return () => {
                button.onclick = null;
                recognition.onend = null;
                recognition.onerror = null;
                recognition.onresult = null;
                if (listening) recognition.abort();
            };
        }
    """,
)

INVENTORY_STYLES = """
<style>
.inventory-table {
    width: 100%;
    margin: 0 0 1rem;
    border-collapse: collapse;
    table-layout: fixed;
    font-variant-numeric: tabular-nums;
}
.inventory-table th, .inventory-table td {
    padding: .6rem .5rem;
    border-bottom: 1px solid var(--st-border-color, #8886);
    text-align: right;
    vertical-align: top;
    overflow-wrap: anywhere;
}
.inventory-table :is(th, td):first-child { text-align: left; }
.inventory-table :is(th, td):not(:first-child) { white-space: nowrap; }
.inventory-table th:nth-child(1) { width: 40%; }
.inventory-table th:nth-child(2) { width: 16%; }
.inventory-table th:nth-child(3) { width: 20%; }
.inventory-table th:nth-child(4) { width: 24%; }
[class*="st-key-category-sort-"] [data-testid="stHorizontalBlock"] {
    flex-wrap: nowrap;
    gap: .5rem;
}
[class*="st-key-category-sort-"] [data-testid="stColumn"] {
    flex: 1 1 0;
    min-width: 0;
}
@media (max-width: 640px) {
    [data-testid="stMainBlockContainer"] { padding-inline: .75rem; }
    .inventory-table th, .inventory-table td {
        font-size: .8rem;
        padding-inline: .25rem;
    }
    .inventory-table th:nth-child(1) { width: 35%; }
    .inventory-table th:nth-child(2) { width: 19%; }
    .inventory-table th:nth-child(3) { width: 21%; }
    .inventory-table th:nth-child(4) { width: 25%; }
    .inventory-table .inventory-large-number { font-size: .6rem; }
    .inventory-table td:first-child {
        white-space: normal;
        word-break: normal;
        overflow-wrap: anywhere;
    }
}
</style>
"""


def initialize(db):
    # Serialize schema checks across browser sessions during the first launch.
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY,
                category TEXT NOT NULL,
                name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity >= 0),
                expiry TEXT NOT NULL,
                servings INTEGER CHECK (servings >= 0)
            )
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(inventory)")}
        if "servings" not in columns:
            db.execute("ALTER TABLE inventory ADD COLUMN servings INTEGER CHECK (servings >= 0)")


def require_password():
    password = os.getenv("INVENTORY_PASSWORD")
    if not password or st.session_state.get("authenticated"):
        return
    with st.form("login", clear_on_submit=True):
        entered = st.text_input("閲覧・編集用パスワード", type="password")
        if st.form_submit_button("ログイン"):
            if hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
                st.session_state.authenticated = True
                st.rerun()
            st.error("パスワードが違います。")
    st.stop()


def digits(label, value, width, minimum, maximum):
    if not re.fullmatch(rf"[0-9]{{1,{width}}}", value):
        raise ValueError(f"「{label}」は半角数字で入力してください。")
    number = int(value)
    if not minimum <= number <= maximum:
        raise ValueError(f"「{label}」は {minimum}～{maximum} の範囲で入力してください。")
    return number


def save_item(db, item, category, name, quantity, servings, year, month):
    category, name = category.strip(), name.strip()
    if not category or not name:
        raise ValueError("カテゴリと商品名を入力してください。")
    quantity = digits("個数", quantity, 9, 0, 999999999)
    servings = digits("何食分", servings, 9, 0, 999999999)
    year = digits("賞味期限の年", year, 4, 1, 9999)
    month = digits("賞味期限の月", month, 2, 1, 12)
    values = (category, name, quantity, servings, f"{year:04d}-{month:02d}")
    with db:
        if item is None:
            db.execute("""
                INSERT INTO inventory (category, name, quantity, servings, expiry)
                VALUES (?, ?, ?, ?, ?)
            """, values)
        else:
            result = db.execute("""
                UPDATE inventory SET category=?, name=?, quantity=?, servings=?, expiry=?
                WHERE id=? AND category=? AND name=? AND quantity=? AND servings IS ? AND expiry=?
            """, (*values, item["id"], *(item[field] for field in FIELDS)))
            if not result.rowcount:
                raise ValueError("在庫が変更されました。ページを更新してから編集してください。")


def item_form(db, item):
    revision = st.session_state.get("new_form_revision", 0)
    prefix = f"new-{revision}" if item is None else f"edit-{tuple(item)!r}"
    values = dict.fromkeys(FIELDS, "") if item is None else dict(item)
    year, _, month = values["expiry"].partition("-")
    with st.form(prefix):
        left, right = st.columns(2)
        category = left.text_input("カテゴリ", value=values["category"])
        name = right.text_input("商品名", value=values["name"])
        left, right = st.columns(2)
        quantity = left.text_input("個数", value=str(values["quantity"]))
        servings = right.text_input(
            "何食分", value="" if values["servings"] is None else str(values["servings"])
        )
        left, right = st.columns(2)
        year = left.text_input("賞味期限（年）", value=year, placeholder=str(date.today().year))
        month = right.text_input("賞味期限（月）", value=month, placeholder="1〜12")
        if st.form_submit_button("登録" if item is None else "更新", type="primary"):
            try:
                save_item(db, item, category, name, quantity, servings, year, month)
            except ValueError as error:
                st.error(str(error))
            else:
                if item is None:
                    st.session_state.new_form_revision = revision + 1
                st.session_state.notice = "登録しました。" if item is None else "更新しました。"
                st.rerun()


def sort_category(category, field_key, order_key):
    orders = st.session_state.get("category_sort_preferences", {})
    preference = (st.session_state[field_key], st.session_state[order_key])
    st.session_state.category_sort_preferences = {**orders, category: preference}


def sort_value(row, field):
    if field == "name":
        return row["name"].casefold()
    return row[field]


def show_category(category, rows, index):
    field, descending = st.session_state.get("category_sort_preferences", {}).get(
        category, ("expiry", False)
    )
    st.html(f"<h2>{escape(category)}</h2>")
    field_key = f"sort-field-{category}"
    order_key = f"sort-order-{category}"
    with st.container(key=f"category-sort-{index}"):
        field_column, order_column = st.columns(2, gap="small")
        field = field_column.selectbox(
            "並び替え項目", SORT_FIELDS, index=list(SORT_FIELDS).index(field),
            format_func=SORT_FIELDS.__getitem__, key=field_key,
            on_change=sort_category, args=(category, field_key, order_key),
        )
        descending = order_column.selectbox(
            "並び順", SORT_ORDERS, index=int(descending),
            format_func=SORT_ORDERS.__getitem__, key=order_key,
            on_change=sort_category, args=(category, field_key, order_key),
        )
    st.caption(f"{len(rows)} 件")
    # Missing serving counts appear last in both directions.
    known = [row for row in rows if row[field] is not None]
    unknown = [row for row in rows if row[field] is None]
    ordered = sorted(known, key=lambda row: sort_value(row, field), reverse=descending) + unknown
    table_rows = []
    for row in ordered:
        servings = "未入力" if row["servings"] is None else row["servings"]
        quantity_class = "inventory-large-number" if row["quantity"] >= 1000000 else ""
        servings_class = (
            "inventory-large-number" if row["servings"] is not None and row["servings"] >= 1000000
            else ""
        )
        table_rows.append(f"""
            <tr>
                <td>{escape(row['name'])}</td>
                <td class="{quantity_class}">{row['quantity']}</td>
                <td class="{servings_class}">{servings}</td>
                <td>{escape(row['expiry'])}</td>
            </tr>
        """)
    st.html(
        '<table class="inventory-table"><thead><tr>'
        '<th scope="col">商品名</th><th scope="col">数量</th>'
        '<th scope="col">何食分</th><th scope="col">消費期限</th>'
        '</tr></thead><tbody>' + "".join(table_rows) + '</tbody></table>'
    )


def apply_voice_search():
    result = st.session_state.get(VOICE_KEY)
    transcript = result.get("transcript") if result is not None else None
    if isinstance(transcript, str) and transcript.strip():
        st.session_state[SEARCH_KEY] = transcript.strip()


def show_list(rows):
    keyword = st.text_input(
        "検索", placeholder="カテゴリまたは商品名", key=SEARCH_KEY
    ).strip().casefold()
    voice_input(key=VOICE_KEY, on_transcript_change=apply_voice_search)
    visible = [
        row for row in rows
        if keyword in row["category"].casefold() or keyword in row["name"].casefold()
    ]
    st.caption(f"{len(visible)} / {len(rows)} 件")
    groups = defaultdict(list)
    for row in visible:
        groups[row["category"]].append(row)
    if groups:
        st.html(INVENTORY_STYLES)
        for index, category in enumerate(sorted(groups, key=str.casefold)):
            show_category(category, groups[category], index)
    elif rows:
        st.info("検索条件に一致する在庫はありません。")
    else:
        st.info("登録された在庫はありません。")


def manage_inventory(db, rows):
    with st.expander("新規登録", expanded=not rows):
        item_form(db, None)
    if rows:
        by_id = {row["id"]: row for row in rows}
        with st.expander("編集・削除"):
            selected = st.selectbox(
                "在庫を選択", by_id, index=None, placeholder="在庫を選択",
                format_func=lambda item_id: (
                    f"{by_id[item_id]['category']} / {by_id[item_id]['name']} "
                    f"（{by_id[item_id]['expiry']}・#{item_id}）"
                ),
            )
            if selected is not None:
                item = by_id[selected]
                item_form(db, item)
                with st.form(f"delete-{tuple(item)!r}"):
                    confirmed = st.checkbox("この在庫を削除する")
                    if st.form_submit_button("削除"):
                        if confirmed:
                            with db:
                                result = db.execute("""
                                    DELETE FROM inventory WHERE id=? AND category=? AND name=?
                                    AND quantity=? AND servings IS ? AND expiry=?
                                """, (selected, *(item[field] for field in FIELDS)))
                            st.session_state.notice = (
                                "削除しました。" if result.rowcount else
                                "在庫が変更されました。最新の一覧を確認してください。"
                            )
                            st.rerun()
                        else:
                            st.error("削除するには確認欄にチェックを入れてください。")


def show_inventory(db):
    rows = db.execute("""
        SELECT id, category, name, quantity, servings, expiry
        FROM inventory ORDER BY expiry, category, name, id
    """).fetchall()
    total_servings = sum(row["servings"] or 0 for row in rows)
    st.metric("全在庫の何食分（合計）", f"{total_servings:,} 食分")
    if notice := st.session_state.pop("notice", None):
        st.success(notice)
    listing, manage = st.tabs(["在庫一覧", "登録・編集・削除"])
    with listing:
        show_list(rows)
    with manage:
        manage_inventory(db, rows)


def main():
    st.set_page_config(page_title="在庫管理", layout="wide")
    st.title("在庫管理")
    require_password()
    try:
        with closing(sqlite3.connect(DB_PATH)) as db:
            db.row_factory = sqlite3.Row
            initialize(db)
            show_inventory(db)
    except sqlite3.Error:
        st.error("在庫データを読み書きできません。保存先とアクセス権限を確認してください。")


if __name__ == "__main__":
    main()
