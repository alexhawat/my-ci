function localMidnight(value) {
  const [year, month, day] = value.split('-').map(Number);
  const date = new Date(0);
  date.setHours(0, 0, 0, 0);
  date.setFullYear(year, month - 1, day);
  return date;
}

export function matchesPeriod({days = 0, from = '', through = ''}, now) {
  if (!from && !through) return days ? timestamp => timestamp >= now - days * 86400000 : () => true;
  const start = localMidnight(from || through);
  const end = localMidnight(through || from);
  if (start > end) return () => false;
  // Advance the local date so spring and autumn clock changes still cover the whole day.
  end.setDate(end.getDate() + 1);
  return timestamp => timestamp != null && timestamp >= start.getTime() && timestamp < end.getTime();
}
