import { useEffect, useState, type ReactNode } from 'react';
import type { ApiError, Schemas } from '../api/client';
import { describeProblem } from '../lib/problems';

/** The one h1 of a page. It stays mounted while the page loads so that focus is not lost. */
export function PageHeading({ title, children }: { title: string; children: ReactNode }) {
  useEffect(() => {
    document.title = `${title} - ProofMerge`;
  }, [title]);
  return <h1 tabIndex={-1}>{children}</h1>;
}

export function ProblemNotice({ error, onRetry }: { error: ApiError; onRetry?: (() => void) | undefined }) {
  const text = describeProblem(error);
  return (
    <div className="notice notice-error" role="alert">
      <p><strong>{text.title}.</strong> {text.action}</p>
      <p className="quiet">
        Code <code>{error.code}</code>
        {error.extra.traceId ? <>, request <code>{error.extra.traceId}</code></> : null}
      </p>
      {text.signIn ? <a className="button" href="/v1/auth/github/start">Sign in with GitHub</a> : null}
      {text.retry && onRetry ? <button type="button" onClick={onRetry}>Try again</button> : null}
    </div>
  );
}

export function Loading({ what, lines = 4 }: { what: string; lines?: number }) {
  return (
    <div className="loading" role="status">
      <span className="visually-hidden">Loading {what}</span>
      {Array.from({ length: lines }, (_, index) => <span key={index} className="loading-line" aria-hidden="true" />)}
    </div>
  );
}

const PATHS = {
  pass: 'M3 8.5 6.5 12 13 4.5',
  fail: 'M4 4l8 8M12 4l-8 8',
  inconclusive: 'M5.5 5.5C6 2.800 10.500 3 10.500 5.800 10.500 8 8 7.800 8 10M8 13v.5',
  pending: 'M3 8h.5M8 8h.5M13 8h-.5',
};

/** The server's verdict as icon and word. Anything without one is never styled as success. */
export function VerdictMark({ verdict, pending }: { verdict: Schemas['RunSummary']['verdict']; pending?: string }) {
  const kind = verdict ?? 'pending';
  const word = verdict === 'pass' ? 'Pass' : verdict === 'fail' ? 'Fail'
    : verdict === 'inconclusive' ? 'Inconclusive' : (pending ?? 'No verdict');
  return (
    <span className={`verdict verdict-${kind}`}>
      <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
        <path d={PATHS[kind]} fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
      </svg>
      {word}
    </span>
  );
}

export interface Column<T> {
  header: string;
  cell: (row: T) => ReactNode;
  numeric?: boolean;
}

/** A table that reads as stacked records on narrow screens; explicit roles keep its semantics there. */
export function DataTable<T>(props: {
  caption: string;
  captionHidden?: boolean;
  columns: Column<T>[];
  rows: T[];
  rowKey: (row: T, index: number) => string;
  empty?: ReactNode;
}) {
  const { caption, columns, rows, rowKey } = props;
  if (!rows.length && props.empty) return <>{props.empty}</>;
  return (
    <table role="table">
      <caption className={props.captionHidden ? 'visually-hidden' : undefined}>{caption}</caption>
      <thead role="rowgroup">
        <tr role="row">
          {columns.map((column) => (
            <th key={column.header} role="columnheader" scope="col" className={column.numeric ? 'num' : undefined}>
              {column.header}
            </th>
          ))}
        </tr>
      </thead>
      <tbody role="rowgroup">
        {rows.map((row, index) => (
          <tr key={rowKey(row, index)} role="row">
            {columns.map((column) => (
              <td key={column.header} role="cell" data-label={column.header} className={column.numeric ? 'num' : undefined}>
                <div className="cell">{column.cell(row)}</div>
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function CopyButton({ text, label }: { text: string; label: string }) {
  const [status, setStatus] = useState('');
  return (
    <span>
      <button
        type="button"
        onClick={() => {
          Promise.resolve(navigator.clipboard?.writeText(text) ?? Promise.reject(new Error('unavailable'))).then(
            () => setStatus('Copied'),
            () => setStatus('Copying failed. Select the text and copy it.'),
          );
        }}
      >
        {label}
      </button>{' '}
      <span role="status" className="quiet">{status}</span>
    </span>
  );
}

export function Sha({ value }: { value: string }) {
  return <code title={value}>{value.slice(0, 8)}</code>;
}
