import type { Segment, Trace } from '../lib/trace';

/** Up to this many statements each one is its own tick; beyond it, a run is one counted bar. */
const TICK_LIMIT = 80;
const MIN_UNITS = 24;

function Lane({ segments, units, arm, y }: { segments: Segment[]; units: number; arm: 'base' | 'head'; y: number }) {
  const unit = 100 / Math.max(units, MIN_UNITS);
  const ticks = units <= TICK_LIMIT;
  return (
    <g className={`lane-${arm}`}>
      <line x1="0" x2="100%" y1={y + 18} y2={y + 18} className="lane-rule" />
      {segments.map((segment) =>
        ticks
          ? Array.from({ length: segment.count }, (_, index) => (
              <rect
                key={`${segment.start}-${index}`}
                x={`${(segment.start + index) * unit}%`}
                y={y}
                width={`${unit * 0.7}%`}
                height="18"
              />
            ))
          : (
              <g key={segment.start}>
                <rect
                  x={`${segment.start * unit}%`}
                  y={y}
                  width={`${Math.max(segment.count * unit - 0.3, 0.6)}%`}
                  height="18"
                />
              </g>
            ),
      )}
    </g>
  );
}

/**
 * Two lanes, base above head, on one axis. The graphic is a summary of the table that follows it, so it
 * carries a text label and hides its marks from assistive technology.
 */
export function PairedTrace({ trace, noun, caption }: { trace: Trace; noun: string; caption: string }) {
  const unit = 100 / Math.max(trace.units, MIN_UNITS);
  const divergence = trace.divergence;
  // In the gap before the first differing statement, so the hairline does not sit on a tick.
  const at = divergence ? Math.max(divergence.at - 0.15, 0) * unit : 0;
  const group = divergence ? trace.groups[divergence.group]! : null;
  const summary = `Base ran ${trace.baseTotal} ${noun}, head ran ${trace.headTotal}.`;
  return (
    <figure className="trace">
      <figcaption className="visually-hidden">{caption}. {summary}</figcaption>
      <div className="trace-grid">
        <div className="trace-names" aria-hidden="true">
          <span>Base</span>
          <span>Head</span>
        </div>
        <svg className="trace-plot" width="100%" height="56" role="img" aria-label={summary}>
          <Lane segments={trace.base} units={trace.units} arm="base" y={4} />
          <Lane segments={trace.head} units={trace.units} arm="head" y={32} />
          {divergence ? <line x1={`${at}%`} x2={`${at}%`} y1="0" y2="56" className="divergence-rule" /> : null}
        </svg>
        <div className="trace-totals" aria-hidden="true">
          <span>{trace.baseTotal}</span>
          <span>{trace.headTotal}</span>
        </div>
      </div>
      {group ? (
        <p className="trace-divergence">
          Lanes first differ at {noun.slice(0, -1)} {divergence!.at + 1}: <code>{group.label}</code>, {group.base} in base and{' '}
          {group.head} in head.
        </p>
      ) : (
        <p className="trace-divergence">Both lanes recorded the same counts.</p>
      )}
    </figure>
  );
}

/** Two bars whose lengths compare two counts across rows sharing one scale. */
export function CompactTrace({ base, head, max }: { base: number; head: number; max: number }) {
  const scale = Math.max(max, MIN_UNITS);
  const bar = (count: number, y: number, arm: string) => {
    if (count > TICK_LIMIT || scale > TICK_LIMIT) {
      return <rect className={`lane-${arm}`} x="0" y={y} width={`${(count / scale) * 100}%`} height="6" />;
    }
    return (
      <g className={`lane-${arm}`}>
        {Array.from({ length: Math.ceil(count) }, (_, index) => (
          <rect key={index} x={`${(index / scale) * 100}%`} y={y} width={`${70 / scale}%`} height="6" />
        ))}
      </g>
    );
  };
  return (
    <svg className="compact-trace" width="100%" height="16" role="img" aria-label={`Base ${base}, head ${head}`}>
      {bar(base, 1, 'base')}
      {bar(head, 9, 'head')}
    </svg>
  );
}
