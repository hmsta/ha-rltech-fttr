const ETHERNET_SIGHTING_COLUMNS = [
  ["mac", "MAC"],
  ["ip", "IP"],
  ["hostname", "Hostname"],
  ["vendor", "Vendor"],
  ["ap_alias", "AP"],
  ["port", "Port"],
  ["seen_at", "Seen At"],
];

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
        .toolbar, .pager, .mobile-sort { display: flex; align-items: center; gap: 8px; }
        .pager { margin-top: 10px; flex-wrap: wrap; }
        .pager[hidden] { display: none; }
        input, select, button {
          background: var(--card-background-color, white);
          border: 1px solid var(--divider-color, #ddd);
          border-radius: 6px;
          color: inherit;
          font: inherit;
          padding: 8px;
        }
        input, select { flex: 1; min-width: 0; }
        button:disabled { opacity: 0.5; }
        .table { overflow-x: auto; }
        table { width: 100%; border-collapse: collapse; }
        th, td { border-bottom: 1px solid var(--divider-color); padding: 7px 6px; text-align: left; }
        ha-card, .table, table, th, td, input, .mobile-list {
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
        .mobile-list, .mobile-sort { display: none; }
        .mobile-sort { margin-top: 8px; }
        .mobile-row {
          border-bottom: 1px solid var(--divider-color);
          display: grid;
          gap: 5px;
          padding: 10px 0;
          overflow-wrap: anywhere;
        }
        .mobile-fields {
          display: grid;
          gap: 4px 10px;
          grid-template-columns: repeat(2, minmax(0, 1fr));
        }
        .mobile-label {
          color: var(--secondary-text-color);
          display: block;
          font-size: 11px;
        }
        .mobile-value { display: block; font-size: 13px; }
        @media (max-width: 760px) {
          ha-card { padding: 10px; }
          .table { display: none; }
          .mobile-list { display: block; }
          .mobile-sort { display: flex; }
        }
      </style>
      <ha-card>
        <h2>Ethernet sightings</h2>
        <div class="toolbar">
          <input type="search" aria-label="Search Ethernet sightings" placeholder="Search sightings" autocomplete="off">
          <button id="refresh" type="button">Refresh</button>
        </div>
        <div class="mobile-sort">
          <select id="mobile-sort" aria-label="Sort field">
            ${ETHERNET_SIGHTING_COLUMNS.map(([key, label]) => `<option value="${key}">${label}</option>`).join("")}
          </select>
          <button id="mobile-sort-dir" type="button" title="Sort direction"></button>
        </div>
        <p class="status" id="status" aria-live="polite">Loading sightings…</p>
        <div class="sighting-results">
          <div class="table">
            <table>
              <thead><tr>
                ${ETHERNET_SIGHTING_COLUMNS.map(([key, label]) => `<th scope="col"><button type="button" data-sort="${key}">${label}</button></th>`).join("")}
              </tr></thead>
              <tbody></tbody>
            </table>
          </div>
          <div class="mobile-list" role="list" aria-label="Ethernet sightings"></div>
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
        this._setSort(key, key === this._sortKey ? -this._sortDir : 1);
      });
    }
    this.shadowRoot.getElementById("mobile-sort").addEventListener("change", (event) => {
      this._setSort(event.target.value, 1);
    });
    this.shadowRoot.getElementById("mobile-sort-dir").addEventListener("click", () => {
      this._setSort(this._sortKey, -this._sortDir);
    });
    this._renderSortControls();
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

  _setSort(key, direction) {
    this._sortKey = key;
    this._sortDir = direction;
    this._page = 0;
    this._renderSortControls();
    this._refresh();
  }

  _renderSortControls() {
    const ascending = this._sortDir === 1;
    this.shadowRoot.querySelector("th[aria-sort]")?.removeAttribute("aria-sort");
    this.shadowRoot.querySelector(`[data-sort="${this._sortKey}"]`).parentElement.setAttribute(
      "aria-sort", ascending ? "ascending" : "descending",
    );
    this.shadowRoot.getElementById("mobile-sort").value = this._sortKey;
    const button = this.shadowRoot.getElementById("mobile-sort-dir");
    button.textContent = ascending ? "↑" : "↓";
    button.setAttribute("aria-label", ascending ? "Sort descending" : "Sort ascending");
  }

  _hasSightingsSelection() {
    const selection = this.shadowRoot.getSelection?.() ?? document.getSelection();
    if (!selection || selection.isCollapsed) return false;
    const results = this.shadowRoot.querySelector(".sighting-results");
    if (results.contains(selection.anchorNode) || results.contains(selection.focusNode)) return true;
    return selection.getComposedRanges?.({shadowRoots: [this.shadowRoot]}).some(
      range => results.contains(range.startContainer) || results.contains(range.endContainer),
    ) ?? false;
  }

  async _refresh({background = false} = {}) {
    if (!this.isConnected || !this._config || !this._hass) return;
    if (background && this._hasSightingsSelection()) return;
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
      if (requestId === this._requestId && (!background || !this._hasSightingsSelection())) {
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
    const mobileRows = document.createDocumentFragment();
    for (const row of result.rows) {
      const values = {
        ...row,
        ap_alias: row.ap_alias || row.ap_mac,
        port: `LAN ${row.port}`,
        seen_at: format.format(row.seen_at * 1000),
      };
      const mainKey = row.hostname ? "hostname" : row.ip ? "ip" : "mac";
      const tr = document.createElement("tr");
      const mobileRow = document.createElement("div");
      mobileRow.className = "mobile-row";
      mobileRow.setAttribute("role", "listitem");
      const main = document.createElement("strong");
      main.textContent = values[mainKey];
      const fields = document.createElement("div");
      fields.className = "mobile-fields";
      for (const [key, label] of ETHERNET_SIGHTING_COLUMNS) {
        const value = values[key] ?? "";
        const cell = tr.insertCell();
        cell.textContent = value;
        if (key === "ap_alias") cell.title = row.ap_mac;
        if (key === mainKey) continue;
        const field = document.createElement("div");
        const title = document.createElement("span");
        title.className = "mobile-label";
        title.textContent = label;
        const text = document.createElement("span");
        text.className = "mobile-value";
        text.textContent = value;
        if (key === "ap_alias") text.title = row.ap_mac;
        field.append(title, text);
        fields.append(field);
      }
      rows.append(tr);
      mobileRow.append(main, fields);
      mobileRows.append(mobileRow);
    }
    this.shadowRoot.querySelector("tbody").replaceChildren(rows);
    this.shadowRoot.querySelector(".mobile-list").replaceChildren(mobileRows);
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
