// A row may belong to more than one category (e.g. open and ready to merge).
// Exclusions take precedence. An empty inclusion list admits every category.
export function categoryPredicate(selection) {
  const values = Array.isArray(selection) ? selection : selection ? [selection] : [];
  const included = new Set(values.filter(value => !value.startsWith('!')));
  const excluded = new Set(values.filter(value => value.startsWith('!')).map(value => value.slice(1)));
  return (...categories) => !categories.some(value => excluded.has(value)) &&
    (!included.size || categories.some(value => included.has(value)));
}
