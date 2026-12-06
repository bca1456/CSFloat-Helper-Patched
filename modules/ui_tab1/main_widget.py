# modules/ui_tab1/main_widget.py

import logging
import os
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QCompleter, QLabel, QMenu
from modules.messagebox import critical, information
from PyQt6.QtGui import QIcon
from PyQt6.QtCore import Qt, QSettings, pyqtSignal, pyqtSlot, QEvent, QThreadPool

from modules.theme import Theme
from modules.api import (
    get_user_info, get_inventory_data, get_stall_data, get_schema,
    get_purchased_assets, purchase_item_key, bulk_delist,
)
from modules.workers import ApiWorker, KeepOnlineWorker
from modules.loading_spinner import LoadingOverlay
from modules.collections_manager import update_collections_from_schema, get_collections, needs_update
from modules.utils import key_id, migrate_settings, shutdown_image_pool
from .constants import refresh_collections
from modules.models.columns import (
    COL_NAME, COL_CSFLOAT_LOGIN, COL_STICKERS, COL_KEYCHAINS, COL_FLOAT, COL_SEED,
    COL_DAYS, COL_PRICE, COL_LISTING_ID, COL_ASSET_ID, COL_CREATED_AT,
    COL_PRICE_VALUE, COL_API_KEY, COL_COLLECTION, COL_RARITY, COL_WEAR,
    COL_DEF_INDEX, COL_PAINT_INDEX, COL_INSPECT_LINK, COL_ICON_URL,
    COL_STICKER_INDEX, COL_KEYCHAIN_INDEX, COL_BOUGHT,
    DEFAULT_COLUMN_WIDTHS,
    COLUMN_LAYOUT_VERSION,
)
from modules.models.inventory_store import InventoryStore
from .custom_widgets import CustomToolTip, AccountSettingsDialog, ToggleSwitch
from .ui_components import (
    create_filter_inputs, create_float_filters,
    create_collection_filter, create_rarity_buttons, create_condition_buttons,
    create_action_buttons, create_inventory_table, change_icon_color,
)
from .filters import FilterController
from .table_population import TablePopulator
from .item_operations import ItemOperations
from .delegates import PriceDelegate, IconDelegate


def _steam_id_from_user(user_info):
    """Извлекает Steam ID из ответа /me (несколько возможных ключей и перебор полей)."""
    if not user_info:
        return None
    # Известные ключи API (в порядке приоритета)
    for key in ("steam_id", "steamid", "steamid64", "steam_id_64", "id", "user_id", "userId"):
        val = user_info.get(key)
        if val is not None and val != "":
            s = str(val).strip()
            if s and (s.isdigit() or s.startswith("7656")):
                return s
    # Запас: любое поле со значением, похожим на Steam ID (длинное число или 7656...)
    for key, val in user_info.items():
        if val is None:
            continue
        s = str(val).strip()
        if s.isdigit() and len(s) >= 10:
            return s
        if s.startswith("7656") and s[4:].isdigit():
            return s
    return None


def _listing_asset_id(stall_entry):
    obj = stall_entry.get("item") or {}
    return obj.get("asset_id") or stall_entry.get("asset_id")


def _listing_contract_id(stall_entry):
    return stall_entry.get("id") or stall_entry.get("listing_id")


def _listing_name(stall_entry):
    obj = stall_entry.get("item") or {}
    return (obj.get("market_hash_name") or stall_entry.get("market_hash_name")
            or "Unknown")


def _check_and_delist_missing(api_key, stall_data, inventory_asset_ids,
                              inventory_listing_ids):
    """Находит выставленные лоты, которых нет в инвентаре, и снимает их с продажи."""
    missing = []
    seen = set()
    matched = 0
    has_listing_ids = bool(inventory_listing_ids)

    for st in stall_data or []:
        asset_id = _listing_asset_id(st)
        contract_id = _listing_contract_id(st)
        if not contract_id:
            continue

        # Основная проверка — по Steam asset_id. Если его нет в stall,
        # используем listing_id из /me/inventory. Непроверяемые лоты не трогаем.
        if asset_id:
            present = str(asset_id) in inventory_asset_ids
        elif has_listing_ids:
            present = str(contract_id) in inventory_listing_ids
        else:
            continue

        if present:
            matched += 1
            continue

        key = str(asset_id) if asset_id else f"listing:{contract_id}"
        if key in seen:
            continue
        seen.add(key)
        missing.append({
            "asset_id": str(asset_id) if asset_id else "",
            "contract_id": str(contract_id),
            "name": _listing_name(st),
        })

    if not missing:
        return {"api_key": api_key, "delisted": [], "failed": []}

    if matched == 0:
        # Ни один лот не сопоставился с инвентарём — это почти наверняка
        # проблема данных (неполный инвентарь/неверный Steam ID), а не то,
        # что все предметы пропали. Ничего не снимаем, чтобы не навредить.
        logging.warning(
            "Startup listing check: no matches for account %s (%s listings) — skipped",
            key_id(api_key)[:8], len(missing),
        )
        return {
            "api_key": api_key, "delisted": [], "failed": [],
            "note": ("Could not verify the listings of this account against "
                     "the inventory (nothing matched), so nothing was removed."),
        }

    try:
        resp = bulk_delist(api_key, [m["contract_id"] for m in missing])
    except Exception as exc:
        logging.error("Startup delist failed for account %s: %s",
                      key_id(api_key)[:8], exc)
        resp = None

    if resp:
        return {"api_key": api_key, "delisted": missing, "failed": []}
    return {"api_key": api_key, "delisted": [], "failed": missing}


def _apply_purchase_info(items, purchases):
    """Проставляет предметам информацию о покупке на CSFloat по стабильному ключу."""
    if not purchases:
        return items
    for item in items:
        info = purchases.get(purchase_item_key(item))
        if info:
            item["bought_on_csfloat"] = info
    return items


class Tab1(QWidget):
    apikey_changed = pyqtSignal(str)

    def __init__(self, api_keys, icon_path, parent=None, check_listed_on_startup=False):
        super().__init__(parent)

        self.api_keys = api_keys
        self.icon_path = icon_path
        self.check_listed_on_startup = check_listed_on_startup
        self._startup_delisted = []
        self._startup_failed = []
        self._startup_notes = []
        self._startup_check_shown = False
        self._startup_checks_pending = 0
        self._startup_checks_run = 0
        self.settings = QSettings("MyCompany", "SteamInventoryApp")

        migrate_settings(api_keys)

        saved_id = self.settings.value("default_api_key", "")
        self.default_api_key = next(
            (k for k in api_keys if key_id(k) == saved_id),
            api_keys[0],
        )

        self.store = InventoryStore(api_keys, parent=self)
        self.filter_ctrl = FilterController(parent=self)

        for api_key in self.api_keys:
            desc = self.settings.value(f"account_{key_id(api_key)}_description", "", type=str)
            self.store.account_descriptions[api_key] = desc

        self.price_sort_order = Qt.SortOrder.AscendingOrder
        self.days_sort_order = Qt.SortOrder.AscendingOrder
        self.name_sort_order = Qt.SortOrder.AscendingOrder
        self.float_sort_order = Qt.SortOrder.AscendingOrder
        self.seed_sort_order = Qt.SortOrder.AscendingOrder
        self.login_sort_order = Qt.SortOrder.AscendingOrder
        self.bought_sort_order = Qt.SortOrder.AscendingOrder

        self.tooltip = CustomToolTip()

        self.keep_online_worker = None
        self.init_keep_online_worker()

        self.initUI()

    def init_keep_online_worker(self):
        """Initialize Keep Online Worker."""
        self.keep_online_worker = KeepOnlineWorker()
        self.keep_online_worker.error_occurred.connect(self.on_keep_online_error)

        active_keys = []
        for api_key in self.api_keys:
            if self.settings.value(f"account_{key_id(api_key)}_keep_online", False, type=bool):
                active_keys.append(api_key)

        if active_keys:
            self.keep_online_worker.set_api_keys(active_keys)
            self.keep_online_worker.start()

    def on_keep_online_error(self, api_key: str, error_msg: str):
        """Handle Keep Online errors."""
        logging.warning(f"Keep Online error for {api_key[:8]}...: {error_msg}")

    def open_account_settings(self, api_key: str):
        """Open account settings dialog."""
        dialog = AccountSettingsDialog(api_key, self.settings, self)
        dialog.settings_saved.connect(self.on_settings_saved)
        dialog.exec()

    def on_settings_saved(self, api_key: str, keep_online: bool, description: str):
        """Handle account settings saved."""
        self.store.account_descriptions[api_key] = description
        self.settings.setValue(f"account_{key_id(api_key)}_keep_online", keep_online)
        self.settings.setValue(f"account_{key_id(api_key)}_description", description)
        self.settings.sync()

        if keep_online:
            self.keep_online_worker.add_api_key(api_key)
            if not self.keep_online_worker.isRunning():
                self.keep_online_worker.start()
        else:
            self.keep_online_worker.remove_api_key(api_key)

        logging.debug("Settings saved for %s... Keep Online: %s", api_key[:8], keep_online)

    def initUI(self):
        central_widget = QWidget(self)
        main_layout = QVBoxLayout(central_widget)
        self.setLayout(main_layout)

        self.name_filter, self.sticker_filter = create_filter_inputs(self)
        self.name_filter.textChanged.connect(self.apply_filters)
        self.sticker_filter.textChanged.connect(self.apply_filters)

        self.float_min_filter, self.float_max_filter = create_float_filters(self)
        self.float_min_filter.textChanged.connect(self.apply_filters)
        self.float_max_filter.textChanged.connect(self.apply_filters)

        self.collection_edit, self.dropdown_button = create_collection_filter(
            self, self.apply_filters,
        )

        self.rarity_buttons = create_rarity_buttons(self, self.update_rarity_filters)
        self.condition_buttons = create_condition_buttons(self, self.update_condition_filters)

        self.price_input, self.action_buttons = create_action_buttons(
            self, self.icon_path, {
                "sell": self.sell_items,
                "change_price": self.change_item_price,
                "delist": self.delist_items,
                "swap": self.swap_items,
                "user_info": self.show_user_info,
            },
        )

        self.inventory_table = create_inventory_table(
            self, self.icon_path, self.handle_header_click,
        )

        self._price_delegate = PriceDelegate(self.icon_path, self.inventory_table)
        self._sticker_delegate = IconDelegate(self.tooltip, self.inventory_table)
        self._keychain_delegate = IconDelegate(self.tooltip, self.inventory_table)
        self.inventory_table.setItemDelegateForColumn(COL_PRICE, self._price_delegate)
        self.inventory_table.setItemDelegateForColumn(COL_STICKERS, self._sticker_delegate)
        self.inventory_table.setItemDelegateForColumn(COL_KEYCHAINS, self._keychain_delegate)
        self.inventory_table.setMouseTracking(True)
        self.inventory_table.viewport().installEventFilter(self)
        self.inventory_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.inventory_table.customContextMenuRequested.connect(self._show_context_menu)

        self._loading_overlay = LoadingOverlay(self.inventory_table)

        self.populator = TablePopulator(
            self.inventory_table, self.icon_path,
        )
        self.populator.on_finished = self._check_loading_complete

        self.ops = ItemOperations(
            self.inventory_table, self.store, self.icon_path,
            self, self.apply_filters,
        )
        self.ops.asset_index = self.populator.asset_index
        self.ops.bind_price_input(self.price_input)
        self.ops.bind_action_buttons(self.action_buttons)

        self.filter_ctrl.bind(self.inventory_table, {
            "name_filter": self.name_filter,
            "sticker_filter": self.sticker_filter,
            "float_min_filter": self.float_min_filter,
            "float_max_filter": self.float_max_filter,
            "collection_edit": self.collection_edit,
        })

        self.load_column_widths()

        self.theme_switch = ToggleSwitch(self, show_text=False, size=(28, 14))
        self.theme_switch.setChecked(Theme.current_theme == "dark")
        self.theme_switch.toggled_signal.connect(self._on_theme_toggle)

        self.status_label = QLabel(self)
        self.status_label.setStyleSheet(self._status_label_style())

        self.inventory_table.selectionModel().selectionChanged.connect(
            lambda: self._update_status_label()
        )

        self._position_theme_switch()

    def _on_theme_toggle(self, checked):
        self.window().switch_theme()

    def _position_theme_switch(self):
        if hasattr(self, 'theme_switch'):
            self.theme_switch.move(self.width() - 40, self.height() - 24)
        if hasattr(self, 'status_label'):
            self.status_label.move(20, self.height() - 26)

    def _reset_filters_before_load(self):
        """Сбрасывает фильтры перед загрузкой, чтобы не скрывать новые/добавленные строки."""
        self.name_filter.clear()
        self.sticker_filter.clear()
        self.float_min_filter.clear()
        self.float_max_filter.clear()
        self.collection_edit.clear()

        self.filter_ctrl.selected_conditions.clear()
        self.filter_ctrl.selected_rarities.clear()
        self.filter_ctrl.stattrack_filter = False
        self.filter_ctrl.souvenir_filter = False

        for btn in self.rarity_buttons:
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)
        for btn in self.condition_buttons:
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)

    def _status_label_style(self):
        return (
            f"color: {Theme.TEXT_SECONDARY}; "
            f"font-size: {Theme.FONT_SIZE_SMALL + 1}pt; "
            f"font-family: '{Theme.FONT_FAMILY}';"
        )

    def _update_status_label(self):
        table = self.inventory_table
        total = table.rowCount()
        visible = 0
        on_sale = 0
        for row in range(total):
            if not table.isRowHidden(row):
                visible += 1
                item = table.item(row, COL_LISTING_ID)
                if item and item.text():
                    on_sale += 1

        selected = len(table.selectionModel().selectedRows())

        filters_active = visible != total
        if filters_active:
            text = f"Items: {visible}/{total} | On Sale: {on_sale} | Selected: {selected}"
        else:
            text = f"Items: {total} | On Sale: {on_sale} | Selected: {selected}"

        self.status_label.setText(text)
        self.status_label.adjustSize()

    def _show_context_menu(self, pos):
        item = self.inventory_table.itemAt(pos)
        if not item:
            return

        row = item.row()
        menu = QMenu(self.window())
        menu.setStyleSheet(Theme.menu_style())

        item_info_action = menu.addAction("Item Info")
        item_info_action.triggered.connect(lambda: self._show_item_info(row))

        menu.exec(self.inventory_table.mapToGlobal(pos))

    def _show_item_info(self, row):
        from .item_info_dialog import ItemInfoDialog

        name_item = self.inventory_table.item(row, COL_NAME)
        if not name_item:
            return

        market_hash_name = name_item.text()
        def _col_text(col):
            item = self.inventory_table.item(row, col)
            return item.text() if item else ""

        inspect_item = self.inventory_table.item(row, COL_INSPECT_LINK)
        inspect_link = inspect_item.text() if inspect_item else ""
        sig = (inspect_item.data(Qt.ItemDataRole.UserRole) if inspect_item else "") or ""

        dlg = ItemInfoDialog(
            market_hash_name=market_hash_name,
            def_index=_col_text(COL_DEF_INDEX),
            paint_index=_col_text(COL_PAINT_INDEX),
            sticker_index=_col_text(COL_STICKER_INDEX),
            inspect_link=inspect_link,
            sig=sig,
            wear_name=_col_text(COL_WEAR),
            api_key=_col_text(COL_API_KEY),
            icon_url=_col_text(COL_ICON_URL),
            keychain_index=_col_text(COL_KEYCHAIN_INDEX),
            collection=_col_text(COL_COLLECTION),
            rarity=_col_text(COL_RARITY),
            parent=self.window(),
        )
        dlg.price_selected.connect(self._on_item_info_price)
        dlg.exec()

    def _on_item_info_price(self, cents):
        self.price_input.setText(f"{cents / 100:.2f}")

    def refresh_styles(self):
        """Переприменить стили всех виджетов после смены темы."""
        from modules.models.columns import COL_KEYCHAINS
        from .constants import RARITY_COLOR_MAP

        # Фильтры
        self.name_filter.setStyleSheet(Theme.input_style())
        self.sticker_filter.setStyleSheet(Theme.input_style())
        self.float_min_filter.setStyleSheet(Theme.input_style())
        self.float_max_filter.setStyleSheet(Theme.input_style())
        self.collection_edit.setStyleSheet(Theme.input_style_with_placeholder())
        self.dropdown_button.setStyleSheet(Theme.dropdown_button())
        self.price_input.setStyleSheet(Theme.input_style())

        # Кнопки условий
        labels = ["FN", "MW", "FT", "WW", "BS"]
        for i, btn in enumerate(self.condition_buttons):
            if i == 0:
                pos = "first"
            elif i == len(labels) - 1:
                pos = "last"
            else:
                pos = "middle"
            btn.setStyleSheet(Theme.condition_button(pos))

        # Кнопки редкости
        rarities = list(RARITY_COLOR_MAP.keys())
        for i, btn in enumerate(self.rarity_buttons):
            if i < len(rarities):
                btn.setStyleSheet(Theme.rarity_button(RARITY_COLOR_MAP[rarities[i]]))

        # Иконки действий
        icon_map = {
            "sell": "sell.png",
            "change_price": "change.png",
            "delist": "delist.png",
            "relist": "swap.png",
            "user_info": "info.png",
        }
        for key, btn in self.action_buttons.items():
            icon_file = icon_map.get(key)
            if icon_file:
                full_path = os.path.join(self.icon_path, icon_file)
                colored = change_icon_color(full_path, Theme.PRIMARY)
                btn.setIcon(QIcon(colored))

        # Таблица
        self.inventory_table.setStyleSheet(Theme.table_style())
        self.inventory_table.horizontalHeader().setStyleSheet(Theme.table_header_style())

        # Иконка keychain в заголовке
        keychain_path = os.path.join(self.icon_path, "keychain.png")
        if os.path.exists(keychain_path):
            colored = change_icon_color(keychain_path, Theme.PRIMARY)
            self.inventory_table.horizontalHeaderItem(COL_KEYCHAINS).setIcon(QIcon(colored))

        # Делегаты — перерисовка с новыми цветами
        self.inventory_table.viewport().update()

        # Тултип
        self.tooltip.setStyleSheet(Theme.tooltip_style())
        self.theme_switch.update()
        self.status_label.setStyleSheet(self._status_label_style())

    def eventFilter(self, obj, event):
        if obj is self.inventory_table.viewport():
            et = event.type()
            if et in (QEvent.Type.Leave, QEvent.Type.Wheel):
                self.tooltip.hide()
            elif et == QEvent.Type.MouseMove:
                idx = self.inventory_table.indexAt(event.pos())
                if not idx.isValid() or idx.column() not in (COL_STICKERS, COL_KEYCHAINS):
                    self.tooltip.hide()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)

        if hasattr(self, 'inventory_table'):
            new_table_height = self.height() - 132 - 34
            if new_table_height >= 620:
                self.inventory_table.setFixedHeight(new_table_height)

        self._position_theme_switch()

    def load_data(self, threadpool):
        """Load data from API."""
        self._reset_filters_before_load()
        self.store.clear()
        self.store.stall_total_count = len(self.api_keys)
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        self._pending_user_results = {}  # key_id(api_key) -> result (user_info, inventory и т.д.)
        self._startup_delisted = []
        self._startup_failed = []
        self._startup_notes = []
        self._startup_check_shown = False
        self._startup_checks_pending = 0
        self._startup_checks_run = 0

        self.inventory_table.setRowCount(0)
        self.inventory_table.setSortingEnabled(False)
        self.ops._set_buttons_enabled(False)
        self._loading_overlay.start("Loading inventory...")

        if needs_update():
            schema_worker = ApiWorker(self.fetch_schema)
            schema_worker.signals.result.connect(self.handle_schema_result)
            schema_worker.signals.error.connect(self.handle_schema_error)
            threadpool.start(schema_worker)

        # Сначала ждём user+inventory по всем аккаунтам, затем запускаем stall по каждому с его инвентарём.
        for api_key in self.api_keys:
            worker = ApiWorker(self.fetch_user_and_inventory, api_key)
            worker.signals.result.connect(self.handle_api_result)
            worker.signals.error.connect(self.handle_api_error)
            threadpool.start(worker)

    def fetch_schema(self):
        """Fetch schema from API."""
        return get_schema()

    @pyqtSlot(object)
    def handle_schema_result(self, schema_data):
        """Handle schema result."""
        if schema_data:
            updated = update_collections_from_schema(schema_data)
            if updated:
                refresh_collections()
                self.update_collection_completer()
        else:
            logging.warning("Failed to load schema")

    @pyqtSlot(tuple)
    def handle_schema_error(self, error):
        """Handle schema error."""
        e, tb = error
        logging.error(f"Schema Error: {e}\n{tb}")

    def update_collection_completer(self):
        collections = get_collections()
        completer = QCompleter(collections, self)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.activated.connect(self.on_collection_selected)
        self.collection_edit.setCompleter(completer)

    def fetch_all_data(self, api_key, steam_id):
        """Fetch user info, inventory, stall and purchases in parallel (cached steam_id)."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=4) as pool:
            user_future = pool.submit(get_user_info, api_key)
            inv_future = pool.submit(get_inventory_data, api_key)
            stall_future = pool.submit(get_stall_data, api_key, steam_id)
            purchases_future = pool.submit(get_purchased_assets, api_key)

            return {
                "api_key": api_key,
                "user_info": user_future.result(),
                "inventory": inv_future.result(),
                "stall": stall_future.result() or [],
                "purchases": purchases_future.result() or {},
            }

    def fetch_user_and_inventory(self, api_key):
        """Fetch user info and inventory in parallel (no cached steam_id)."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            user_future = pool.submit(get_user_info, api_key)
            inv_future = pool.submit(get_inventory_data, api_key)
            user_info = user_future.result()
            inventory = inv_future.result()

        return {"api_key": api_key, "user_info": user_info, "inventory": inventory}

    @pyqtSlot(object)
    def handle_full_result(self, result):
        """Handle result when all 3 requests ran in parallel (cached steam_id)."""
        api_key = result.get("api_key")
        user_info = result.get("user_info")
        inventory = result.get("inventory")
        stall_data = result.get("stall", [])
        purchases = result.get("purchases") or {}

        inventory = _apply_purchase_info(inventory or [], purchases)
        self.store.purchases[api_key] = purchases
        self.store.add_user_result(api_key, user_info, inventory)
        self.store.add_stall_result(stall_data)

        kid = key_id(api_key)[:8] if api_key else "?"
        logging.debug("Stall (full): account %s, stall_items=%s, inv_count=%s", kid, len(stall_data), len(inventory) if inventory else 0)

        # Обновляем кэш steam_id на случай смены аккаунта
        steam_id = _steam_id_from_user(user_info)
        if steam_id:
            self.settings.setValue(f"account_{key_id(api_key)}_steam_id", steam_id)

        account_inventory = [item for item in self.store.inventory if item.get("api_key") == api_key]
        self.populator.append(account_inventory, stall_data)
        self._update_status_label()

    @pyqtSlot(object)
    def handle_api_result(self, result):
        """Собираем user+inventory по аккаунтам; когда все есть — добавляем в store и запускаем stall по каждому."""
        api_key = result.get("api_key")
        kid = key_id(api_key)
        pending = getattr(self, "_pending_user_results", None)
        if pending is None:
            return
        pending[kid] = result
        if len(pending) != len(self.api_keys):
            return
        self._start_all_stall_workers()

    @pyqtSlot(tuple)
    def handle_api_error(self, error):
        """Handle API error одного из user+inventory; добавляем заглушку и проверяем, можно ли запускать stall."""
        e, tb = error
        logging.error(f"API Error: {e}\n{tb}")
        critical(self, "API Error", f"An error occurred while fetching data:\n{e}")

        # Чтобы не блокировать запуск stall: помечаем аккаунт как «получен» с пустым результатом.
        # Какой именно аккаунт упал — неизвестно из сигнала, поэтому добавляем заглушку только если
        # в pending ещё не хватает одного (иначе просто завершаем).
        pending = getattr(self, "_pending_user_results", None)
        if pending is not None and len(pending) < len(self.api_keys):
            for ak in self.api_keys:
                if key_id(ak) not in pending:
                    pending[key_id(ak)] = {"api_key": ak, "user_info": None, "inventory": []}
                    break
            if len(pending) == len(self.api_keys):
                self._start_all_stall_workers()
                return
        self.store.add_stall_result([])
        self._check_loading_complete()

    def _start_all_stall_workers(self):
        """Добавляет все накопленные user+inventory в store и запускает stall-воркер для каждого со своим инвентарём."""
        pending = getattr(self, "_pending_user_results", None)
        if not pending or len(pending) != len(self.api_keys):
            return
        current_gen = getattr(self, "_load_generation", 0)
        for ak in self.api_keys:
            res = pending.get(key_id(ak))
            if not res:
                continue
            user_info = res.get("user_info")
            raw_inventory = res.get("inventory")
            inventory_ok = raw_inventory is not None
            inventory = raw_inventory or []
            self.store.add_user_result(ak, user_info, inventory)

            steam_id = _steam_id_from_user(user_info)
            kid8 = key_id(ak)[:8]
            if steam_id:
                self.settings.setValue(f"account_{key_id(ak)}_steam_id", steam_id)
                logging.debug("Stall (async): account %s, steam_id=%s***, inv=%s", kid8, str(steam_id)[:8], len(inventory))
            else:
                logging.warning("No steam_id for account %s; keys=%s", kid8, list(user_info.keys()) if user_info else [])

            account_inventory = list(inventory)
            worker = ApiWorker(
                self._fetch_stall_with_inventory,
                ak, steam_id, account_inventory, inventory_ok,
            )
            worker.signals.result.connect(lambda r, g=current_gen: self._handle_stall_result_with_gen(r, g))
            worker.signals.error.connect(lambda err, a=ak, inv=account_inventory: self.handle_stall_error(err, a, inv))
            QThreadPool.globalInstance().start(worker)

    def fetch_stall_data(self, api_key, steam_id):
        """Fetch stall data."""
        if not steam_id:
            return {"api_key": api_key, "stall": []}

        stall_data = get_stall_data(api_key, steam_id)
        return {"api_key": api_key, "stall": stall_data or []}

    def _fetch_stall_with_inventory(self, api_key, steam_id, account_inventory,
                                    inventory_ok=True):
        """Загружает stall и историю покупок параллельно, возвращая результат вместе с инвентарём."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            stall_future = pool.submit(self.fetch_stall_data, api_key, steam_id)
            purchases_future = pool.submit(get_purchased_assets, api_key)
            result = stall_future.result()
            result["purchases"] = purchases_future.result() or {}

        result["inventory"] = account_inventory
        result["inventory_ok"] = inventory_ok
        return result

    def _handle_stall_result_with_gen(self, result, generation):
        """Обработка stall: инвентарь берём из результата воркера (передан при старте)."""
        api_key = result.get("api_key")
        stall_data = result.get("stall", [])
        account_inventory = result.get("inventory")  # передан в _fetch_stall_with_inventory
        purchases = result.get("purchases") or {}

        kid = key_id(api_key)[:8] if api_key else "?"
        logging.debug("Stall (async done): account %s, stall_items=%s", kid, len(stall_data))

        if generation != getattr(self, "_load_generation", 0):
            logging.debug("Stall result ignored (stale generation %s)", generation)
            self._update_status_label()
            self._check_loading_complete()
            return

        if api_key:
            self.store.purchases[api_key] = purchases
        self.store.add_stall_result(stall_data)

        if account_inventory is None:
            account_inventory = [item for item in self.store.inventory if item.get("api_key") == api_key]

        # Показываем ТОЛЬКО реальный инвентарь из /me/inventory.
        # Раньше сюда добавлялись предметы из stall, которых нет в инвентаре.
        # Именно такие «фантомные» строки можно было выставить на продажу,
        # что приводило к failed trades и санкциям CSFloat.
        purchases = self.store.purchases.get(api_key, {})
        account_inventory = _apply_purchase_info(account_inventory, purchases)

        inventory_ok = result.get("inventory_ok", True)
        if (self.check_listed_on_startup and inventory_ok and account_inventory
                and stall_data):
            # Сначала проверяем, что все лоты реально есть в инвентаре,
            # и только потом показываем строки. Если инвентарь не загрузился
            # (inventory_ok=False) — проверку не делаем, чтобы ничего не снять зря.
            self._start_startup_listing_check(
                api_key, stall_data, account_inventory, generation,
            )
            return

        self._append_account_rows(account_inventory, stall_data)

    def _append_account_rows(self, account_inventory, stall_data):
        self.populator.append(account_inventory, stall_data)
        self._update_status_label()

    def _username_for_api_key(self, api_key):
        for u in self.store.user_infos:
            if u.get("api_key") == api_key:
                return str(u.get("username") or "")
        return ""

    def _start_startup_listing_check(self, api_key, stall_data, account_inventory,
                                     generation):
        inventory_asset_ids = {
            str(it.get("asset_id")) for it in account_inventory if it.get("asset_id")
        }
        inventory_listing_ids = {
            str(it.get("listing_id"))
            for it in account_inventory if it.get("listing_id")
        }
        self._startup_checks_pending += 1
        self._startup_checks_run += 1
        worker = ApiWorker(
            _check_and_delist_missing,
            api_key, stall_data, inventory_asset_ids, inventory_listing_ids,
        )
        worker.signals.result.connect(
            lambda res: self._on_startup_listing_check_result(
                res, stall_data, account_inventory, generation,
            )
        )
        worker.signals.error.connect(
            lambda err: self._on_startup_listing_check_error(
                err, stall_data, account_inventory,
            )
        )
        QThreadPool.globalInstance().start(worker)

    def _on_startup_listing_check_result(self, result, stall_data,
                                         account_inventory, generation):
        self._startup_checks_pending = max(0, self._startup_checks_pending - 1)
        if generation != getattr(self, "_load_generation", 0):
            logging.debug("Startup listing check ignored (stale generation %s)", generation)
            return

        delisted = result.get("delisted") or []
        failed = result.get("failed") or []
        note = result.get("note")
        username = self._username_for_api_key(result.get("api_key"))

        if note:
            login = f"[{username}] " if username else ""
            self._startup_notes.append(f"{login}{note}")

        if delisted:
            delisted_contracts = {entry["contract_id"] for entry in delisted}
            delisted_assets = {
                entry["asset_id"] for entry in delisted if entry.get("asset_id")
            }
            for item in account_inventory:
                if (str(item.get("asset_id")) in delisted_assets
                        or str(item.get("listing_id")) in delisted_contracts):
                    item.pop("listing_id", None)
            stall_data = [
                st for st in stall_data
                if str(_listing_contract_id(st)) not in delisted_contracts
            ]

        for entry in delisted:
            entry["username"] = username
        for entry in failed:
            entry["username"] = username

        self._startup_delisted.extend(delisted)
        self._startup_failed.extend(failed)
        if delisted or failed:
            logging.info(
                "Startup listing check: delisted=%s, failed=%s",
                len(delisted), len(failed),
            )

        self._append_account_rows(account_inventory, stall_data)

    def _on_startup_listing_check_error(self, error, stall_data, account_inventory):
        self._startup_checks_pending = max(0, self._startup_checks_pending - 1)
        e, tb = error
        logging.error("Startup listing check failed: %s\n%s", e, tb)
        self._append_account_rows(account_inventory, stall_data)

    def handle_stall_error(self, error, api_key=None, inventory=None):
        """Handle stall data error; без stall всё равно добавляем строки инвентаря."""
        e, tb = error
        logging.error("Stall Data Error for account %s: %s", (key_id(api_key)[:8] if api_key else "?"), e)

        self.store.add_stall_result([])
        if api_key:
            account_inventory = inventory if inventory is not None else [item for item in self.store.inventory if item.get("api_key") == api_key]
            account_inventory = _apply_purchase_info(account_inventory, self.store.purchases.get(api_key, {}))
            self.populator.append(account_inventory, [])
        self._check_loading_complete()

    def _check_loading_complete(self):
        """Включает UI когда все данные загружены и вставлены в таблицу."""
        self._update_status_label()
        if (self.store.all_stalls_loaded()
                and not self.populator._processing
                and self._startup_checks_pending == 0):
            self.inventory_table.setSortingEnabled(True)
            self.ops._set_buttons_enabled(True)
            self._loading_overlay.stop()
            self._show_startup_listing_report()

    def _show_startup_listing_report(self):
        """Показывает одно окно с результатами стартовой проверки лотов."""
        if not self.check_listed_on_startup or self._startup_check_shown:
            return
        delisted = self._startup_delisted
        failed = self._startup_failed
        notes = self._startup_notes
        self._startup_check_shown = True

        lines = []
        if delisted:
            lines.append("Removed from sale (not found in inventory):")
            for entry in delisted:
                login = entry.get("username") or ""
                prefix = f"[{login}] " if login else ""
                lines.append(f"  • {prefix}{entry['name']}")
        if failed:
            if lines:
                lines.append("")
            lines.append("Could not remove (delist failed):")
            for entry in failed:
                login = entry.get("username") or ""
                prefix = f"[{login}] " if login else ""
                lines.append(f"  • {prefix}{entry['name']}")
        if notes:
            if lines:
                lines.append("")
            lines.extend(notes)

        if not lines:
            if self._startup_checks_run == 0:
                lines.append(
                    "Listings check was skipped: the inventory was unavailable "
                    "or there were no active listings."
                )
            else:
                lines.append("Listings check completed.")
                lines.append(
                    "All listed items were found in your inventory. "
                    "Nothing was removed."
                )

        information(self, "Listings Check", "\n".join(lines))

    def apply_filters(self):
        self.filter_ctrl.apply()
        self._update_status_label()

    @pyqtSlot(bool)
    def update_rarity_filters(self, checked):
        btn = self.sender()
        if btn:
            self.filter_ctrl.update_rarity(btn.rarity, checked)
            self._update_status_label()

    @pyqtSlot(bool)
    def update_condition_filters(self, checked):
        btn = self.sender()
        if btn:
            self.filter_ctrl.update_condition(btn.wear_condition, checked)
            self._update_status_label()

    def sell_items(self):
        self.ops.sell_items()

    def change_item_price(self):
        self.ops.change_item_price()

    def delist_items(self):
        self.ops.delist_items()

    def swap_items(self):
        self.ops.swap_items()

    def show_user_info(self):
        self.ops.show_user_info()

    def on_collection_selected(self, text):
        self.collection_edit.setText(text)
        self.apply_filters()

    def handle_header_click(self, logical_index: int):
        if logical_index == COL_NAME:
            self.name_sort_order = (
                Qt.SortOrder.DescendingOrder if self.name_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_NAME, self.name_sort_order)
            self.filter_ctrl.last_sorted_column = COL_NAME
            self.filter_ctrl.last_sort_order = self.name_sort_order

        elif logical_index == COL_CSFLOAT_LOGIN:
            self.login_sort_order = (
                Qt.SortOrder.DescendingOrder if self.login_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_CSFLOAT_LOGIN, self.login_sort_order)
            self.filter_ctrl.last_sorted_column = COL_CSFLOAT_LOGIN
            self.filter_ctrl.last_sort_order = self.login_sort_order

        elif logical_index == COL_FLOAT:
            self.float_sort_order = (
                Qt.SortOrder.DescendingOrder if self.float_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_FLOAT, self.float_sort_order)
            self.filter_ctrl.last_sorted_column = COL_FLOAT
            self.filter_ctrl.last_sort_order = self.float_sort_order

        elif logical_index == COL_SEED:
            self.seed_sort_order = (
                Qt.SortOrder.DescendingOrder if self.seed_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_SEED, self.seed_sort_order)
            self.filter_ctrl.last_sorted_column = COL_SEED
            self.filter_ctrl.last_sort_order = self.seed_sort_order

        elif logical_index == COL_PRICE:
            self.price_sort_order = (
                Qt.SortOrder.DescendingOrder if self.price_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_PRICE_VALUE, self.price_sort_order)
            self.filter_ctrl.last_sorted_column = COL_PRICE_VALUE
            self.filter_ctrl.last_sort_order = self.price_sort_order

        elif logical_index == COL_DAYS:
            self.days_sort_order = (
                Qt.SortOrder.DescendingOrder if self.days_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_CREATED_AT, self.days_sort_order)
            self.filter_ctrl.last_sorted_column = COL_CREATED_AT
            self.filter_ctrl.last_sort_order = self.days_sort_order

        elif logical_index == COL_BOUGHT:
            self.bought_sort_order = (
                Qt.SortOrder.DescendingOrder if self.bought_sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
            self.inventory_table.sortItems(COL_BOUGHT, self.bought_sort_order)
            self.filter_ctrl.last_sorted_column = COL_BOUGHT
            self.filter_ctrl.last_sort_order = self.bought_sort_order

    def load_column_widths(self):
        stored_ver = self.settings.value("tab1_column_layout_version", 0, type=int)
        if stored_ver != COLUMN_LAYOUT_VERSION:
            for i in range(self.inventory_table.columnCount()):
                self.inventory_table.setColumnWidth(i, DEFAULT_COLUMN_WIDTHS.get(i, 0))
            self.settings.setValue("tab1_column_layout_version", COLUMN_LAYOUT_VERSION)
            self.save_column_widths()
            return
        for i in range(self.inventory_table.columnCount()):
            key = f"tab1_column_width_{i}"
            if self.settings.contains(key):
                self.inventory_table.setColumnWidth(i, self.settings.value(key, type=int))
            else:
                self.inventory_table.setColumnWidth(i, DEFAULT_COLUMN_WIDTHS[i])

    def save_column_widths(self):
        for i in range(self.inventory_table.columnCount()):
            self.settings.setValue(f"tab1_column_width_{i}", self.inventory_table.columnWidth(i))

    def cleanup(self):
        """Останавливает фоновые потоки. Вызывается из SteamInventoryApp.closeEvent."""
        if self.keep_online_worker and self.keep_online_worker.isRunning():
            self.keep_online_worker.stop()
            self.keep_online_worker.wait(3000)
        shutdown_image_pool()
