class RltechFttrEthernetSightingsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
    this._page = 0;
    this._pageCount = 1;
    this._requestId = 0;
    this._sortKey = "seen_at";
    this._sortDir = -1;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; min-width: 0; }
        ha-card { padding: 16px; }
        h2 { font-size: 18px; margin: 0 0 12px; }
        .toolbar, .pager { display: flex; align-items: center; gap: 8px; }
        .pager { margin-top: 10px; flex-wrap: wrap; }
        .pager[hidden] { display: none; }
        input, button {
          background: var(--card-background-color, white);
          border: 1px solid var(--divider-color, #ddd);
          border-radius: 6px;
          color: inherit;
          font: inherit;
          padding: 8px;
        }
        input { flex: 1; min-width: 0; }
        button:disabled { opacity: 0.5; }
        .table { overflow-x: auto; }
        table { width: 100%; border-collapse: collapse; }
        th, td { border-bottom: 1px solid var(--divider-color); padding: 7px 6px; text-align: left; }
        ha-card, .table, table, th, td, input {
          -webkit-user-select: text;
          user-select: text;
        }
        th { font-weight: 600; padding: 0; white-space: nowrap; }
        th button {
          background: transparent;
          border: 0;
          cursor: pointer;
          padding: 7px 6px;
          text-align: left;
          width: 100%;
        }
        th[aria-sort="ascending"] button::after { content: " ↑"; }
        th[aria-sort="descending"] button::after { content: " ↓"; }
        td:nth-child(-n+2), td:nth-last-child(-n+2) { white-space: nowrap; }
        .status { color: var(--secondary-text-color); margin: 10px 0; }
        @media (max-width: 480px) {
          ha-card { padding: 10px; }
          th button, td { padding: 6px 3px; font-size: 12px; }
        }
      </style>
      <ha-card>
        <h2>Ethernet sightings</h2>
        <div class="toolbar">
          <input type="search" aria-label="Search Ethernet sightings" placeholder="Search sightings" autocomplete="off">
          <button id="refresh" type="button">Refresh</button>
        </div>
        <p class="status" id="status" aria-live="polite">Loading sightings…</p>
        <div class="table">
          <table>
            <thead><tr>
              <th scope="col"><button type="button" data-sort="mac">MAC</button></th>
              <th scope="col"><button type="button" data-sort="ip">IP</button></th>
              <th scope="col"><button type="button" data-sort="hostname">Hostname</button></th>
              <th scope="col"><button type="button" data-sort="vendor">Vendor</button></th>
              <th scope="col"><button type="button" data-sort="ap_alias">AP</button></th>
              <th scope="col"><button type="button" data-sort="port">Port</button></th>
              <th scope="col" aria-sort="descending"><button type="button" data-sort="seen_at">Seen At</button></th>
            </tr></thead>
            <tbody></tbody>
          </table>
        </div>
        <div class="pager" hidden>
          <button id="previous" type="button" disabled>Previous</button>
          <span id="page"></span>
          <button id="next" type="button" disabled>Next</button>
        </div>
      </ha-card>`;
    this._search = this.shadowRoot.querySelector("input");
    this._search.addEventListener("input", () => {
      clearTimeout(this._searchTimer);
      this._page = 0;
      this._searchTimer = setTimeout(() => this._refresh(), 150);
    });
    this.shadowRoot.getElementById("refresh").addEventListener("click", () => this._refresh());
    this.shadowRoot.getElementById("previous").addEventListener("click", () => this._turnPage(-1));
    this.shadowRoot.getElementById("next").addEventListener("click", () => this._turnPage(1));
    for (const button of this.shadowRoot.querySelectorAll("[data-sort]")) {
      button.addEventListener("click", () => {
        const key = button.dataset.sort;
        this._sortDir = key === this._sortKey ? -this._sortDir : 1;
        this._sortKey = key;
        this._page = 0;
        this._refresh();
      });
    }
  }

  static getStubConfig() {
    return {};
  }

  setConfig(config) {
    this._config = config;
    this._entryId = config.entry_id;
    this._page = 0;
    this._refresh();
  }

  set hass(hass) {
    const initial = !this._hass;
    this._hass = hass;
    if (initial) this._refresh();
  }

  connectedCallback() {
    this._refresh();
    this._refreshTimer = setInterval(() => {
      if (!document.hidden && !this._loading) this._refresh({background: true});
    }, 30000);
  }

  disconnectedCallback() {
    clearInterval(this._refreshTimer);
    clearTimeout(this._searchTimer);
    this._requestId++;
    this._loading = false;
  }

  getCardSize() {
    return 6;
  }

  getGridOptions() {
    return {columns: "full", rows: "auto"};
  }

  _turnPage(direction) {
    const page = this._page + direction;
    if (page < 0 || page >= this._pageCount) return;
    this._page = page;
    this._refresh();
  }

  _hasTableSelection() {
    const selection = this.shadowRoot.getSelection?.() ?? document.getSelection();
    if (!selection || selection.isCollapsed) return false;
    const table = this.shadowRoot.querySelector("table");
    if (table.contains(selection.anchorNode) || table.contains(selection.focusNode)) return true;
    return selection.getComposedRanges?.({shadowRoots: [this.shadowRoot]}).some(
      range => table.contains(range.startContainer) || table.contains(range.endContainer),
    ) ?? false;
  }

  async _refresh({background = false} = {}) {
    if (!this.isConnected || !this._config || !this._hass) return;
    if (background && this._hasTableSelection()) return;
    const requestId = ++this._requestId;
    this._loading = true;
    const status = this.shadowRoot.getElementById("status");
    try {
      if (!this._entryId) {
        const {entries} = await this._hass.callWS({type: "rltech_fttr/get_entries"});
        if (requestId !== this._requestId) return;
        if (entries.length !== 1) {
          throw new Error(entries.length
            ? "Set entry_id to choose an RLTech FTTR integration."
            : "No RLTech FTTR integration loaded.");
        }
        this._entryId = entries[0].entry_id;
      }
      const result = await this._hass.callWS({
        type: "rltech_fttr/get_ethernet_sightings",
        entry_id: this._entryId,
        page: this._page,
        page_size: 25,
        search: this._search.value.trim(),
        sort_key: this._sortKey,
        sort_dir: this._sortDir,
      });
      if (requestId === this._requestId && (!background || !this._hasTableSelection())) {
        this._render(result);
      }
    } catch (error) {
      if (requestId === this._requestId) {
        status.textContent = error?.message || "Unable to load Ethernet sightings.";
      }
    } finally {
      if (requestId === this._requestId) this._loading = false;
    }
  }

  _render(result) {
    this._page = result.page;
    this._pageCount = result.page_count;
    const status = this.shadowRoot.getElementById("status");
    status.textContent = result.total === 0
      ? (result.mqtt_enabled ? "No Ethernet sightings yet." : "Enable MQTT to record Ethernet sightings.")
      : `${result.filtered} of ${result.total} client locations`;
    const format = new Intl.DateTimeFormat(this._hass.locale?.language, {
      dateStyle: "short", timeStyle: "medium",
    });
    const rows = document.createDocumentFragment();
    for (const row of result.rows) {
      const tr = document.createElement("tr");
      tr.insertCell().textContent = row.mac;
      tr.insertCell().textContent = row.ip ?? "";
      tr.insertCell().textContent = row.hostname ?? "";
      tr.insertCell().textContent = row.vendor ?? "";
      const ap = tr.insertCell();
      ap.textContent = row.ap_alias || row.ap_mac;
      ap.title = row.ap_mac;
      tr.insertCell().textContent = `LAN ${row.port}`;
      tr.insertCell().textContent = format.format(row.seen_at * 1000);
      rows.append(tr);
    }
    this.shadowRoot.querySelector("tbody").replaceChildren(rows);
    this.shadowRoot.querySelector("th[aria-sort]")?.removeAttribute("aria-sort");
    this.shadowRoot.querySelector(`[data-sort="${this._sortKey}"]`).parentElement.setAttribute(
      "aria-sort", this._sortDir === 1 ? "ascending" : "descending",
    );
    this.shadowRoot.querySelector(".pager").hidden = this._pageCount <= 1;
    this.shadowRoot.getElementById("previous").disabled = this._page === 0;
    this.shadowRoot.getElementById("next").disabled = this._page + 1 >= this._pageCount;
    this.shadowRoot.getElementById("page").textContent = `${this._page + 1} / ${this._pageCount}`;
  }
}

customElements.define("rltech-fttr-ethernet-sightings-card", RltechFttrEthernetSightingsCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "rltech-fttr-ethernet-sightings-card",
  name: "RLTech FTTR Ethernet Sightings",
  description: "History of wired client MACs and the AP ports that reported them",
});
