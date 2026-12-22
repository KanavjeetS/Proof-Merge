const NANO = 1_000_000_000n;

/** Parse an integer or decimal nano-USD string without floating point; fractions round half up. */
export function parseNano(value: string | null | undefined): bigint | null {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(value ?? '');
  if (!match) return null;
  return BigInt(match[1]!) + ((match[2]?.[0] ?? '0') >= '5' ? 1n : 0n);
}

export function formatNano(nano: bigint | null): string {
  if (nano === null) return 'unknown';
  const whole = (nano / NANO).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  const fraction = (nano % NANO).toString().padStart(9, '0').replace(/0+$/, '').padEnd(2, '0');
  return `$${whole}.${fraction}`;
}

export function formatUsd(value: string | null | undefined): string {
  return formatNano(parseNano(value));
}

/** Cost of `volume` successful tasks at a measured cost per task. A projection, never spend. */
export function project(perTask: string | null | undefined, volume: string): bigint | null {
  const nano = parseNano(perTask);
  if (nano === null || !/^\d{1,12}$/.test(volume)) return null;
  return nano * BigInt(volume);
}
