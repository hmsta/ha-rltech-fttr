class RltechFttrEthernetSightingsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: "open"});
    this._page = 0;
    this._pageCount = 1;
    this._requestId = 0;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; min-width: 0; }
        ha-card { padding: 16px; }
        h2 { font-size: 18px; margin: 0 0 12px; }
        .toolbar, .pager { display: flex; align-items: center; gap: 8px; }
        .pager { margin-top: 10px; flex-wrap: wrap; }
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
        th { font-weight: 600; }
        td:first-child { overflow-wrap: anywhere; }
        td:nth-child(2) { white-space: nowrap; }
        .status { color: var(--secondary-text-color); margin: 10px 0; }
        @media (max-width: 480px) {
          ha-card { padding: 10px; }
          th, td { padding: 6px 3px; font-size: 12px; }
        }
      </style>
      <ha-card>
        <h2>Ethernet sightings</h2>
        <div class="toolbar">
          <input type="search" aria-label="Search Ethernet sightings" placeholder="Search MAC or AP" autocomplete="off">
          <button id="refresh" type="button">Refresh</button>
        </div>
        <p class="status" id="status" aria-live="polite">Loading sightings…</p>
        <div class="table">
          <table>
            <thead><tr><th scope="col">AP</th><th scope="col">MAC</th><th scope="col">Port</th><th scope="col">Seen at</th></tr></thead>
            <tbody></tbody>
          </table>
        </div>
        <div class="pager">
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
      if (!document.hidden && !this._loading) this._refresh();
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

  async _refresh() {
    if (!this.isConnected || !this._config || !this._hass) return;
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
      });
      if (requestId === this._requestId) this._render(result);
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
      : `${result.filtered} of ${result.total} sightings`;
    const format = new Intl.DateTimeFormat(this._hass.locale?.language, {
      dateStyle: "short", timeStyle: "medium",
    });
    const rows = document.createDocumentFragment();
    for (const row of result.rows) {
      const tr = document.createElement("tr");
      tr.insertCell().textContent = row.ap_alias || row.ap_mac;
      tr.cells[0].title = row.ap_mac;
      tr.insertCell().textContent = row.mac;
      tr.insertCell().textContent = `LAN ${row.port}`;
      tr.insertCell().textContent = format.format(row.seen_at * 1000);
      rows.append(tr);
    }
    this.shadowRoot.querySelector("tbody").replaceChildren(rows);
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
