// The sentence a failed request shows. my-ci's own routes answer `{detail}`; the editor's
// compute routes pass mergeCraft's `{error: {code, message}}` through unchanged.
export function requestErrorMessage(body, status) {
  const {detail, error} = body || {};
  if (typeof detail === 'string' && detail) return detail;
  if (detail) return JSON.stringify(detail);
  if (typeof error?.message === 'string' && error.message) return error.message;
  return `Request failed (${status})`;
}
