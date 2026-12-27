// The service returns up to 100 rows and 32 columns at a time. Cell contents
// are strings, including any formulas for which the file has no saved value.
const rowsPerPage = 100;
const columnsPerPage = 32;

export function columnLabel(column) {
  let label = "";
  for (let n = column; n > 0; n = Math.floor((n - 1) / 26))
    label = String.fromCharCode(65 + ((n - 1) % 26)) + label;
  return label;
}

export function cellPosition(value) {
  const match = /^([A-Z]{1,3})([1-9]\d{0,6})$/.exec(value.trim().toUpperCase());
  if (!match) return null;
  let col = 0;
  for (const letter of match[1]) col = col * 26 + letter.charCodeAt(0) - 64;
  const row = Number(match[2]);
  if (col > 16384 || row > 1048576) return null;
  return { row, col, page: Math.ceil(row / rowsPerPage), column: Math.ceil(col / columnsPerPage) };
}

export function showWorkbook({ stage, tools, request, message, failed, signal, el, button, glyph }) {
  const bar = el("div", "sheet-bar");
  const address = el("input", "sheet-address");
  address.setAttribute("aria-label", "Go to cell");
  address.title = "Enter a cell address, such as B12";
  address.maxLength = 10;
  address.autocomplete = "off";
  address.spellcheck = false;
  const value = el("div", "sheet-value");
  value.setAttribute("aria-live", "polite");
  bar.append(address, value);
  const scroll = el("div", "sheet-scroll");
  const sheets = el("select");
  sheets.setAttribute("aria-label", "Worksheet");
  const picker = el("div", "sheet-picker");
  picker.append(glyph("file-spreadsheet"), sheets);
  let grid, selected, pending = false;

  function controls(label, before, after, change) {
    const group = el("div", "sheet-pager");
    const text = el("span");
    const prev = button("Previous " + label, before, () => change(-1), "plain square", true);
    const next = button("Next " + label, after, () => change(1), "plain square", true);
    group.append(prev, text, next);
    return { group, text, prev, next };
  }
  const rows = controls("rows", "arrow-up", "arrow-down",
    (delta) => load(grid.sheet, grid.page + delta, grid.column));
  const cols = controls("columns", "chevron-left", "chevron-right",
    (delta) => load(grid.sheet, grid.page, grid.column + delta));

  function select(cell, focus = false) {
    if (selected) {
      selected.tabIndex = -1;
      selected.classList.remove("current-cell");
    }
    selected = cell;
    selected.tabIndex = 0;
    selected.classList.add("current-cell");
    address.value = selected.dataset.address;
    address.setCustomValidity("");
    value.textContent = selected.textContent;
    value.scrollTop = 0;
    if (focus) {
      selected.focus({ preventScroll: true });
      selected.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function render(data) {
    const table = el("table", "sheet-table");
    table.setAttribute("aria-label", data.sheets[data.sheet - 1]);
    const header = table.createTHead().insertRow();
    header.append(el("th"));
    const letters = data.rows[0].map((_, i) => columnLabel(i + data.startColumn));
    for (const letter of letters) {
      const heading = el("th", "", letter);
      heading.scope = "col";
      header.append(heading);
    }
    const body = table.createTBody();
    data.rows.forEach((cells, r) => {
      const row = body.insertRow();
      const number = data.startRow + r;
      const heading = el("th", "", number);
      heading.scope = "row";
      row.append(heading);
      cells.forEach((text, i) => {
        const cell = row.insertCell();
        cell.textContent = text;
        cell.dataset.address = letters[i] + number;
        cell.tabIndex = -1;
      });
    });
    scroll.replaceChildren(table);
    scroll.scrollTo(0, 0);
    sheets.replaceChildren(...data.sheets.map((name) => el("option", "", name)));
    sheets.selectedIndex = data.sheet - 1;
    rows.text.textContent = "Rows " + data.startRow + "–" + (data.startRow + data.rows.length - 1);
    cols.text.textContent = "Columns " + letters[0] + "–" + letters.at(-1);
    rows.prev.disabled = data.page === 1;
    rows.next.disabled = data.page === data.pages;
    cols.prev.disabled = data.column === 1;
    cols.next.disabled = data.column === data.columns;
    rows.group.hidden = data.pages === 1;
    cols.group.hidden = data.columns === 1;
    if (!bar.isConnected) {
      stage.replaceChildren(bar, scroll);
      tools.replaceChildren(picker, rows.group, cols.group);
    }
    grid = data;
    select(body.rows[0].cells[1]);
  }

  function invalid() {
    address.setCustomValidity("Enter a cell within the worksheet, such as A1.");
    address.reportValidity();
  }

  async function load(sheet, page, column, target) {
    if (pending || signal.aborted) return;
    if (grid?.sheet === sheet && (page > grid.pages || column > grid.columns)) return invalid();
    pending = true;
    tools.inert = stage.inert = true;
    message("Opening worksheet…");
    try {
      if (grid?.sheet !== sheet || grid.page !== page || grid.column !== column) {
        const data = await (await request("sheet", { sheet, page, column })).json();
        if (signal.aborted) return;
        render(data);
      }
      message();
    } catch (err) {
      if (grid) sheets.selectedIndex = grid.sheet - 1;
      if (!signal.aborted) failed(err);
      return;
    } finally {
      pending = false;
      tools.inert = stage.inert = false;
    }
    if (target) {
      const cell = scroll.querySelector("tbody").rows[target.row - grid.startRow]?.cells[target.col - grid.startColumn + 1];
      if (cell) select(cell, true);
      else invalid();
    }
  }

  sheets.onchange = () => load(sheets.selectedIndex + 1, 1, 1);
  address.onfocus = () => address.select();
  address.oninput = () => address.setCustomValidity("");
  address.onkeydown = (event) => {
    if (event.key !== "Enter") return;
    const target = cellPosition(address.value);
    if (!target) return invalid();
    load(grid.sheet, target.page, target.column, target);
  };
  scroll.onclick = (event) => {
    if (event.target.matches("td")) select(event.target);
  };
  scroll.onkeydown = (event) => {
    const moves = { ArrowLeft: [0, -1], ArrowRight: [0, 1], ArrowUp: [-1, 0], ArrowDown: [1, 0] };
    if (!Object.hasOwn(moves, event.key) || !selected) return;
    event.preventDefault();
    const [dy, dx] = moves[event.key];
    const { row, col } = cellPosition(selected.dataset.address);
    const target = cellPosition(columnLabel(col + dx) + (row + dy));
    if (!target || target.page > grid.pages || target.column > grid.columns) return;
    load(grid.sheet, target.page, target.column, target);
  };
  load(1, 1, 1);
}
