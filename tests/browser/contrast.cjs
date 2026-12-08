// Text contrast measured in the page: the lowest WCAG contrast ratio among the visible
// text inside a root element, each text colour against the background it is painted on
// (ancestors' semi-transparent backgrounds are composited over the page background).
function lowestContrast(selector) {
  const parse = value => {
    const match = value.match(/rgba?\(([^)]+)\)/);
    if (!match) return null;
    const [r, g, b, a = 1] = match[1].split(/[ ,/]+/).filter(Boolean).map(Number);
    return {r, g, b, a};
  };
  const over = (top, bottom) => ({
    r: top.r * top.a + bottom.r * (1 - top.a),
    g: top.g * top.a + bottom.g * (1 - top.a),
    b: top.b * top.a + bottom.b * (1 - top.a),
    a: 1,
  });
  const background = element => {
    const layers = [];
    for (let el = element; el; el = el.parentElement) {
      const colour = parse(getComputedStyle(el).backgroundColor);
      if (colour && colour.a > 0) layers.push(colour);
      if (colour && colour.a >= 1) break;
    }
    let result = {r: 255, g: 255, b: 255, a: 1};
    for (const layer of layers.reverse()) result = over(layer, result);
    return result;
  };
  const luminance = ({r, g, b}) => {
    const channel = value => {
      const s = value / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
  };
  const root = document.querySelector(selector);
  if (!root) throw new Error('No element matches ' + selector);
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let lowest = Infinity, sample = '';
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const element = node.parentElement;
    if (!node.textContent.trim() || !element || !element.checkVisibility?.({visibilityProperty: true, opacityProperty: true})) continue;
    const style = getComputedStyle(element);
    const text = parse(style.color);
    if (!text) continue;
    const bg = background(element);
    const fg = text.a < 1 ? over(text, bg) : text;
    const [light, dark] = [luminance(fg), luminance(bg)].sort((a, b) => b - a);
    const ratio = (light + 0.05) / (dark + 0.05);
    if (ratio < lowest) { lowest = ratio; sample = node.textContent.trim().slice(0, 60); }
  }
  return {ratio: lowest, sample};
}

module.exports = {lowestContrast};
