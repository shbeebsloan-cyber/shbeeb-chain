// Coin logos, drawn as small inline SVGs (32×32) so the wallet needs no image files or icon packages.
// Tokens on another chain get that chain's logo as a small badge (USDC on Polygon, USDT on TRON, ...).

const circle = fill => `<circle cx="16" cy="16" r="16" fill="${fill}"/>`;
const glyph = (ch, { size = 19, rotate = 0, y = 22.6, color = '#fff' } = {}) =>
  `<text x="16" y="${y}" text-anchor="middle" font-size="${size}" font-weight="700" fill="${color}"
    font-family="-apple-system, 'Segoe UI', Arial, sans-serif"${rotate ? ` transform="rotate(${rotate} 16 16)"` : ''}>${ch}</text>`;

const LOGOS = {
  shbc: circle('#f4f1ea') + '<circle cx="16" cy="16" r="14.05" fill="none" stroke="#060400" stroke-width="1.25"/><circle cx="16" cy="16" r="11.65" fill="none" stroke="#060400" stroke-width=".6"/>'
    + '<rect x="10.15" y="10.15" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="13.35" y="10.15" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="16.55" y="10.15" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="19.75" y="10.15" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="10.15" y="13.35" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="13.35" y="13.35" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="16.55" y="13.35" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="19.75" y="13.35" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="10.15" y="16.55" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="13.35" y="16.55" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="16.55" y="16.55" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="19.75" y="16.55" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="10.15" y="19.75" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="13.35" y="19.75" width="2.15" height="2.15" rx=".25" fill="#c4c1ba"/><rect x="16.55" y="19.75" width="2.15" height="2.15" rx=".25" fill="#15130e"/><rect x="19.75" y="19.75" width="2.15" height="2.15" rx=".25" fill="#15130e"/>',
  btc: circle('#F7931A') + glyph('₿', { rotate: 14 }),
  ltc: circle('#345D9D') + '<path fill="#fff" d="M10.427 19.214L9 19.768l.688-2.759 1.444-.58L13.213 8h5.129l-1.519 6.196 1.41-.571-.68 2.75-1.427.571-.848 3.483H23L22.127 24H9.252z"/>',
  doge: circle('#C2A633') + glyph('Ð', { size: 18, y: 22.4 }),
  bch: circle('#0AC18E') + glyph('₿', { rotate: -28 }),
  eth: circle('#627EEA') + `<g fill="#fff">
    <path fill-opacity=".6" d="M16.5 4v8.87l7.5 3.35z"/><path d="M16.5 4L9 16.22l7.5-3.35z"/>
    <path fill-opacity=".6" d="M16.5 21.97v6.03L24 17.62z"/><path d="M16.5 28v-6.03L9 17.62z"/>
    <path fill-opacity=".2" d="M16.5 20.57l7.5-4.35-7.5-3.35z"/><path fill-opacity=".6" d="M9 16.22l7.5 4.35v-7.7z"/></g>`,
  usdt: circle('#26A17B') + '<path fill="#fff" d="M17.922 17.383v-.002c-.11.008-.677.042-1.942.042-1.01 0-1.721-.03-1.971-.042v.003c-3.888-.171-6.79-.848-6.79-1.658 0-.809 2.902-1.486 6.79-1.66v2.644c.254.018.982.061 1.988.061 1.207 0 1.812-.05 1.925-.06v-2.643c3.88.173 6.775.85 6.775 1.658 0 .81-2.895 1.485-6.775 1.657m0-3.59v-2.366h5.414V7.819H8.595v3.608h5.414v2.365c-4.4.202-7.709 1.074-7.709 2.118 0 1.044 3.309 1.915 7.709 2.118v7.582h3.913v-7.584c4.393-.202 7.694-1.073 7.694-2.116 0-1.043-3.301-1.914-7.694-2.117"/>',
  usdc: circle('#2775CA') + glyph('$', { size: 16, y: 21.6 })
    + '<g fill="none" stroke="#fff" stroke-width="1.7" stroke-linecap="round"><path d="M12.2 8.2a9 9 0 0 0 0 15.6"/><path d="M19.8 8.2a9 9 0 0 1 0 15.6"/></g>',
  sol: `<defs><linearGradient id="slg" x1="0" y1="1" x2="1" y2="0"><stop offset="0" stop-color="#9945FF"/><stop offset="1" stop-color="#14F195"/></linearGradient></defs>`
    + circle('#121218') + '<g fill="url(#slg)"><path d="M11 9.4h13l-2.7 3h-13z"/><path d="M8.3 14.5h13l2.7 3H11z"/><path d="M11 19.6h13l-2.7 3h-13z"/></g>',
  tron: circle('#EB0029') + '<g fill="none" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"><path d="M8.5 8.5l16 3.4-9.6 12.6z"/><path d="M8.5 8.5l10 6.2 6-2.8M18.5 14.7l-3.6 9.8"/></g>',
  bnb: circle('#F3BA2F') + '<g fill="#fff"><path d="M16 12.6l3.4 3.4-3.4 3.4-3.4-3.4z"/><path d="M16 6.5l5.9 5.9-2 2L16 10.5l-3.9 3.9-2-2z"/>'
    + '<path d="M16 25.5l-5.9-5.9 2-2 3.9 3.9 3.9-3.9 2 2z"/><path d="M8.2 14l2 2-2 2-2-2z"/><path d="M23.8 14l2 2-2 2-2-2z"/></g>',
  pol: circle('#8247E5') + '<path fill="#fff" d="M20.3 12.6c-.3-.2-.7-.2-1 0l-2.3 1.3-1.5.9-2.3 1.3c-.3.2-.7.2-1 0l-1.8-1c-.3-.2-.5-.5-.5-.9v-2c0-.4.2-.7.5-.9l1.8-1c.3-.2.7-.2 1 0l1.8 1c.3.2.5.5.5.9v1.3l1.5-.9v-1.3c0-.4-.2-.7-.5-.9l-3.3-1.9c-.3-.2-.7-.2-1 0l-3.4 1.9c-.3.2-.5.5-.5.9v3.8c0 .4.2.7.5.9l3.4 1.9c.3.2.7.2 1 0l2.3-1.3 1.5-.9 2.3-1.3c.3-.2.7-.2 1 0l1.8 1c.3.2.5.5.5.9v2c0 .4-.2.7-.5.9l-1.8 1c-.3.2-.7.2-1 0l-1.8-1c-.3-.2-.5-.5-.5-.9v-1.3l-1.5.9v1.3c0 .4.2.7.5.9l3.4 1.9c.3.2.7.2 1 0l3.4-1.9c.3-.2.5-.5.5-.9v-3.8c0-.4-.2-.7-.5-.9z"/>',
  base: circle('#0052FF') + '<path fill="#fff" d="M15.97 25.5a9.5 9.5 0 1 0-9.45-10.43h12.56v1.86H6.52a9.5 9.5 0 0 0 9.45 8.57z"/>',
};
/** Token -> [the token's own logo, the chain it lives on]. */
const TOKENS = { usdc: ['usdc', 'eth'], usdt: ['usdt', 'eth'], usdcpol: ['usdc', 'pol'], usdttrx: ['usdt', 'tron'], wshbc: ['shbc', 'base'], base: ['eth', 'base'] };

let uid = 0;
const svg = (key, size) => {
  // gradient ids must be unique per <svg> on the page
  const n = ++uid, body = LOGOS[key].replace(/id="(\w+)"/g, `id="$1${n}"`).replace(/url\(#(\w+)\)/g, `url(#$1${n})`);
  return `<svg viewBox="0 0 32 32" width="${size}" height="${size}" aria-hidden="true">${body}</svg>`;
};

/** A coin's logo as an element; tokens get their chain's logo as a corner badge. */
export function coinIcon(coin, size = 36) {
  const el = document.createElement('span');
  el.className = 'cicon';
  el.style.width = el.style.height = `${size}px`;
  const [logo, chain] = TOKENS[coin] || [coin, null];
  el.innerHTML = LOGOS[logo] ? svg(logo, size) : '';
  if (chain) {
    const b = document.createElement('span');
    b.className = 'cchain';
    b.innerHTML = svg(chain, Math.round(size * 0.45));
    el.append(b);
  }
  return el;
}
