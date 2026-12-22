export function shortSha(sha: string): string {
  return sha.slice(0, 8);
}

const DATE = new Intl.DateTimeFormat('en-GB', {
  year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: 'UTC',
});

export function formatTime(value: string | null | undefined): string {
  if (!value) return 'not recorded';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : `${DATE.format(date)} UTC`;
}

export function formatDay(value: string): string {
  return formatTime(value).replace(/,? \d\d:\d\d UTC$/, '');
}

export function number(value: number | null | undefined): string {
  return value === null || value === undefined ? 'missing' : String(value);
}

export function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}
