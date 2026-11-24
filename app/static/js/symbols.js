// APRS symbol rendering without the (network-hosted) sprite sheets.
// Common symbols map to emoji from the OS font; everything else falls back
// to a coloured disc showing the symbol character.

const PRIMARY = {
  "!": "🚓", "#": "✳️", "$": "☎️", "%": "📻", "&": "🔀", "'": "🛩️", "(": "📱",
  "*": "❄️", "+": "✝️", ",": "⛺", "-": "🏠", ".": "❌", "/": "🔴", "0": "⭕",
  ":": "🔥", ";": "⛺", "<": "🏍️", "=": "🚆", ">": "🚗", "?": "🖥️", "@": "🌀",
  "A": "🚑", "B": "🚲", "C": "🛶", "E": "👁️", "F": "🚜", "H": "🏨", "I": "📡",
  "K": "🏫", "N": "📟", "O": "🎈", "P": "👮", "R": "🚐", "S": "🛰️", "T": "🖥️",
  "U": "🚌", "V": "🚙", "X": "🚁", "Y": "⛵", "[": "🚶", "\\": "🔺", "]": "📬",
  "^": "✈️", "_": "🌦️", "a": "🚑", "b": "🚲", "c": "🏢", "d": "🚒", "e": "🐎",
  "f": "🚒", "g": "🪂", "h": "🏥", "j": "🚙", "k": "🛻", "l": "💻", "m": "📶",
  "n": "📍", "o": "🚓", "p": "🐕", "r": "📡", "s": "🚤", "t": "🚚", "u": "🚛",
  "v": "🚐", "w": "💧", "x": "📡", "y": "🏡",
};

const ALTERNATE = {
  "!": "⚠️", "#": "✳️", "%": "⚡", "&": "🔀", "'": "💥", "(": "☁️", "*": "🌨️",
  "-": "🏚️", ".": "❓", "0": "⭕", ":": "🧊", ";": "🏕️", "<": "🚩", ">": "🚘",
  "@": "🌀", "A": "📦", "B": "🌫️", "C": "🛡️", "D": "🏭", "E": "💨", "F": "🌫️",
  "H": "🌫️", "I": "🏝️", "J": "⚡", "K": "🚓", "L": "💡", "N": "🛟", "O": "🚀",
  "P": "🅿️", "Q": "🌋", "R": "🍽️", "S": "🛰️", "T": "⛈️", "U": "☀️", "V": "📡",
  "W": "🌊", "X": "💊", "Y": "📡", "[": "☁️", "^": "✈️", "_": "🌦️", "a": "🚨",
  "b": "🌫️", "c": "📯", "e": "🌧️", "f": "🌪️", "g": "🚩", "h": "🏪", "i": "🏠",
  "j": "🚧", "k": "🚙", "m": "🗻", "n": "🔺", "o": "🔘", "p": "🌦️", "q": "🧭",
  "r": "🚻", "s": "🚢", "t": "🌪️", "u": "🚛", "v": "🚐", "w": "🌊", "x": "🎌",
  "y": "📡", "z": "🌍",
};

const NAMES = {
  "/>": "Car", "/-": "House", "/[": "Person", "/b": "Bicycle", "/k": "Truck",
  "/v": "Van", "/j": "Jeep", "/R": "RV", "/<": "Motorcycle", "/Y": "Yacht",
  "/s": "Boat", "/^": "Aircraft", "/'": "Small aircraft", "/X": "Helicopter",
  "/O": "Balloon", "/_": "Weather station", "/#": "Digipeater", "/&": "Gateway",
  "/r": "Antenna", "/y": "House w/ yagi", "/a": "Ambulance", "/f": "Fire truck",
  "/!": "Police", "/h": "Hospital", "/;": "Campground", "/U": "Bus",
  "/=": "Train", "/u": "Semi truck", "/.": "X", "/o": "EOC", "/n": "Node",
  "/c": "Incident command post", "/+": "Red Cross", "/:": "Fire",
  "\\!": "Emergency", "\\n": "Red triangle", "\\.": "Unknown", "\\j": "Work zone",
  "\\'": "Crash site", "\\0": "Circle", "\\<": "Flag", "\\a": "ARES/RACES",
  "\\H": "Haze", "\\s": "Ship", "\\#": "Digipeater (overlay)", "\\&": "Gateway (overlay)",
};

// Curated list for the object picker.
export const COMMON_SYMBOLS = [
  ["/", "/"], ["/", "-"], ["/", ">"], ["/", "["], ["/", "k"], ["/", "v"],
  ["/", "b"], ["/", "Y"], ["/", "^"], ["/", "O"], ["/", "_"], ["/", "#"],
  ["/", "r"], ["/", "a"], ["/", "f"], ["/", "!"], ["/", "h"], ["/", ";"],
  ["/", "c"], ["/", "o"], ["/", "+"], ["/", ":"], ["/", "."], ["\\", "!"],
  ["\\", "n"], ["\\", "j"], ["\\", "'"], ["\\", "0"], ["\\", "<"], ["\\", "a"],
];

export function symbolGlyph(table, code) {
  if (table === "/") return PRIMARY[code] || null;
  return ALTERNATE[code] || null;
}

export function symbolName(table, code) {
  const key = (table === "/" ? "/" : "\\") + code;
  const base = NAMES[key];
  const overlay = table !== "/" && table !== "\\" ? ` (overlay ${table})` : "";
  return (base || `Symbol ${table}${code}`) + overlay;
}

export function symbolHtml(table, code) {
  const g = symbolGlyph(table, code);
  if (g) return `<span class="sym" title="${escapeAttr(symbolName(table, code))}">${g}</span>`;
  return `<span class="sym sym-fallback" title="${escapeAttr(symbolName(table, code))}">${escapeHtml(code)}</span>`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
function escapeAttr(s) { return escapeHtml(s); }
