import React, { useState, useEffect, useRef } from 'react';
import axios from 'axios';
import { useNavigate } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { CELERY_BACKEND_API } from '../../constants/declarations';

// Chatbot card for an agent QC group (api/agent/qc_group.py): the four QC tools'
// parameters and job status, then a comparison table and the model's summary.
// Only the group id is kept in the chat history; the card reloads the group
// from the API, so it picks up where it left off after a page reload.

const POLL_MS = 10000;

const STATUS_COLORS = {
  Success: ['#dcfce7', '#166534'],
  Failure: ['#fee2e2', '#991b1b'],
  Processing: ['#dbeafe', '#1e40af'],
};

const fmt = (v, suffix = '') => (v === null || v === undefined ? '–' : `${typeof v === 'number' ? v.toLocaleString() : v}${suffix}`);

const fmtRuntime = (s) => {
  if (s === null || s === undefined) return '–';
  return s >= 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s} s`;
};

// {"doublets (Scrublet)": 33, ...} -> "33 Scrublet, ..."
const fmtFlags = (flags) => (!flags || !Object.keys(flags).length ? '–'
  : Object.entries(flags).map(([k, v]) => `${v.toLocaleString()} ${k.replace(/^\w+ \((.*)\)$/, '$1')}`).join(', '));

// One row per measure; each tool is a column.
const ROWS = [
  ['Status', (r) => r.status],
  ['Cells after QC', (r) => (r.cells_after === undefined ? '–'
    : `${fmt(r.cells_after)}${r.pct_removed !== null && r.pct_removed !== undefined ? ` (−${r.pct_removed}%)` : ''}`)],
  ['Genes after QC', (r) => fmt(r.genes_after)],
  ['Median genes / cell', (r) => fmt(r.median_genes_per_cell)],
  ['Median counts / cell', (r) => fmt(r.median_counts_per_cell)],
  ['Median % mito', (r) => fmt(r.median_pct_mt)],
  ['Doublets removed', (r) => fmt(r.doublets_removed)],
  ['Doublets flagged, kept', (r) => fmtFlags(r.doublets_flagged)],
  ['Outliers removed', (r) => fmt(r.outliers_removed)],
  ['Outliers flagged, kept', (r) => fmt(r.outliers_flagged)],
  ['min_genes', (r) => fmt(r.settings?.min_genes)],
  ['max_genes', (r) => fmt(r.settings?.max_genes)],
  ['min_cells', (r) => fmt(r.settings?.min_cells)],
  ['pct_counts_mt', (r) => fmt(r.settings?.pct_counts_mt)],
  ['doublet_rate', (r) => fmt(r.settings?.doublet_rate)],
  ['n_top_genes', (r) => fmt(r.settings?.n_top_genes)],
  ['Runtime', (r) => fmtRuntime(r.runtime_s)],
];

const cellStyle = { padding: '3px 6px', textAlign: 'right', whiteSpace: 'nowrap' };

// Warnings, agreement between the tools and per-cluster losses (api/agent/qc_compare.py).
const ComparisonDetails = ({ comparison }) => {
  if (!comparison) return null;
  const { warnings = [], overlap, clusters } = comparison;
  const tools = clusters?.rows?.length ? Object.keys(clusters.rows[0].pct_kept) : [];
  return (
    <div style={{ fontSize: '12px', marginTop: '6px' }}>
      {warnings.length > 0 && (
        <div style={{ color: '#92400e' }}>
          <strong>Warnings</strong>
          <ul style={{ margin: '2px 0', paddingLeft: '18px' }}>{warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
        </div>
      )}
      {overlap && (
        <div style={{ color: '#475569' }}>
          Kept by every tool: {overlap.kept_by_all.toLocaleString()} cells
          {overlap.removed_by_all !== undefined && ` · removed by every tool: ${overlap.removed_by_all.toLocaleString()}`}
        </div>
      )}
      {tools.length > 0 && (
        <details style={{ color: '#475569', marginTop: '2px' }}>
          <summary style={{ cursor: 'pointer' }}>% of each cluster kept ({clusters.reference})</summary>
          <div style={{ overflowX: 'auto' }}>
            <table style={{ borderCollapse: 'collapse', width: '100%' }}>
              <thead>
                <tr>
                  {['Cluster', 'Cells', 'Median genes', 'Median % mito', ...tools].map((h) => (
                    <th key={h} style={{ ...cellStyle, borderBottom: '1px solid #cbd5e1' }}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {clusters.rows.map((c) => (
                  <tr key={c.cluster}>
                    <td style={cellStyle}>{c.cluster}</td>
                    <td style={cellStyle}>{fmt(c.cells)}</td>
                    <td style={cellStyle}>{fmt(c.median_genes)}</td>
                    <td style={cellStyle}>{fmt(c.median_pct_mt)}</td>
                    {tools.map((t) => <td key={t} style={cellStyle}>{fmt(c.pct_kept[t], '%')}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
};

const chip = (status) => {
  const [bg, fg] = STATUS_COLORS[status] || ['#f1f5f9', '#475569'];
  return (
    <span style={{ background: bg, color: fg, borderRadius: '6px', padding: '1px 6px', fontSize: '11px', fontWeight: 600 }}>
      {status || 'Queued'}
    </span>
  );
};

const smallButton = {
  background: '#0f766e', color: 'white', border: 'none', borderRadius: '8px',
  padding: '6px 12px', fontSize: '12px', fontWeight: 600, cursor: 'pointer',
};

const QcGroupCard = ({ groupId, notice }) => {
  const navigate = useNavigate();
  const [group, setGroup] = useState(null);
  const [error, setError] = useState('');
  const [starting, setStarting] = useState(false);
  const [summary, setSummary] = useState(null);
  const [summaryLoading, setSummaryLoading] = useState(false);
  const summaryAsked = useRef(false);

  const load = async () => {
    try {
      const { data } = await axios.get(`${CELERY_BACKEND_API}/agent/qc-group/${groupId}`);
      setGroup(data);
      if (data.summary) setSummary(data.summary);
      setError('');
      return data;
    } catch (e) {
      const gone = e.response?.status === 404;
      setError(gone ? 'This QC group no longer exists.'
        : 'Could not reach the API service to check the QC jobs. Retrying…');
      return gone ? { status: 'gone' } : null;
    }
  };

  const askSummary = async () => {
    setSummaryLoading(true);
    try {
      const { data } = await axios.post(`${CELERY_BACKEND_API}/agent/qc-group/${groupId}/summary`);
      setSummary(data);
    } catch (e) {
      setSummary({ summary: null, unavailable: `The API service returned an error (HTTP ${e.response?.status || 'no response'}).` });
    } finally {
      setSummaryLoading(false);
    }
  };

  // Poll while jobs are queued or running (or the API is unreachable); stop once
  // all four have finished.
  useEffect(() => {
    let timer = null;
    let cancelled = false;
    const tick = async () => {
      const data = await load();
      if (cancelled) return;
      if (!data || data.status === 'running') timer = setTimeout(tick, POLL_MS);
    };
    tick();
    return () => { cancelled = true; if (timer) clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groupId, group?.status === 'running']);

  // Ask for the summary once, when the comparison is complete.
  useEffect(() => {
    if (group?.status === 'done' && !group.summary && !summaryAsked.current) {
      summaryAsked.current = true;
      askSummary();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [group?.status]);

  const runReviewed = async () => {
    setStarting(true);
    try {
      const { data } = await axios.post(`${CELERY_BACKEND_API}/agent/qc-group/${groupId}/run`);
      setGroup(data);
    } catch (e) {
      setError(`Could not start the QC jobs (HTTP ${e.response?.status || 'no response'}).`);
    } finally {
      setStarting(false);
    }
  };

  const openResults = (m) => {
    navigate('/mydata/taskDetails', {
      state: {
        job_id: m.job_id, method: [m.tool], datasetURL: group.input,
        description: `${m.tool} Quality Control for ${group.dataset} (agent QC group)`, process: 'Quality Control',
      },
    });
  };

  if (!group) {
    return <div style={{ fontSize: '13px', color: '#64748b' }}>{error || 'Loading the QC group…'}</div>;
  }

  const done = group.status === 'done';
  const finished = group.members.filter((m) => m.row).length;

  return (
    <div style={{ fontSize: '13px', lineHeight: 1.4 }}>
      <div style={{ fontWeight: 600, marginBottom: '2px' }}>Agent QC: all 4 tools on {group.dataset}</div>
      <div style={{ fontSize: '11px', color: '#64748b', marginBottom: '8px' }}>
        Parameters by {group.model_label}
        {group.status === 'planned' && ' · review them, then run'}
        {group.status === 'running' && ` · ${finished} of 4 finished${group.parallel ? '' : ', running one tool at a time'}`}
        {done && ' · all finished'}
      </div>
      {notice && <div style={{ fontSize: '12px', color: '#92400e', marginBottom: '6px' }}>{notice}</div>}
      {error &&<div style={{ color: '#b91c1c', fontSize: '12px', marginBottom: '6px' }}>{error}</div>}

      {group.members.map((m) => (
        <div key={m.tool} style={{ borderTop: '1px solid #e2e8f0', padding: '6px 0' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '8px', justifyContent: 'space-between' }}>
            <span style={{ fontWeight: 600 }}>{m.tool}</span>
            <span style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              {chip(m.status)}
              {group.status !== 'planned' && (
                <button onClick={() => openResults(m)} style={{ background: 'none', border: 'none', color: '#0f766e', cursor: 'pointer', fontSize: '12px', padding: 0 }}>
                  Results
                </button>
              )}
            </span>
          </div>
          <details style={{ fontSize: '12px', color: '#475569', marginTop: '2px' }} open={group.status === 'planned'}>
            <summary style={{ cursor: 'pointer' }}>
              {Object.keys(m.changed || {}).length
                ? `Changed: ${Object.entries(m.changed).map(([k, v]) => `${k} ${JSON.stringify(v)}`).join(', ')}`
                : 'Tool defaults'}
            </summary>
            {m.source === 'heuristic' && <div>The model wasn't available, so these are the tool defaults adjusted for the dataset.</div>}
            {m.rationale && <div>{m.rationale}</div>}
          </details>
          {m.row?.error && <div style={{ fontSize: '12px', color: '#991b1b', marginTop: '2px' }}>{m.row.error}</div>}
        </div>
      ))}

      {group.status === 'planned' && (
        <div style={{ marginTop: '8px' }}>
          <button onClick={runReviewed} disabled={starting} style={{ ...smallButton, opacity: starting ? 0.6 : 1 }}>
            {starting ? 'Starting…' : 'Run all 4'}
          </button>
        </div>
      )}

      {done && (
        <div style={{ marginTop: '10px' }}>
          <div style={{ fontWeight: 600, marginBottom: '4px' }}>Comparison</div>
          <div style={{ overflowX: 'auto' }}>
            <table style={{ borderCollapse: 'collapse', fontSize: '12px', width: '100%' }}>
              <thead>
                <tr>
                  <th style={{ textAlign: 'left', padding: '3px 6px', borderBottom: '1px solid #cbd5e1' }}>
                    {group.cells_before ? `${group.cells_before.toLocaleString()} cells before` : ''}
                  </th>
                  {group.members.map((m) => (
                    <th key={m.tool} style={{ textAlign: 'right', padding: '3px 6px', borderBottom: '1px solid #cbd5e1' }}>{m.tool}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {ROWS.map(([label, cell]) => (
                  <tr key={label}>
                    <td style={{ padding: '3px 6px', color: '#475569', whiteSpace: 'nowrap' }}>{label}</td>
                    {group.members.map((m) => (
                      <td key={m.tool} style={{ padding: '3px 6px', textAlign: 'right', whiteSpace: 'nowrap' }}>{m.row ? cell(m.row) : '–'}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div style={{ fontSize: '11px', color: '#94a3b8', marginTop: '2px' }}>
            {group.comparison?.metrics_source === 'input'
              ? 'Medians are computed from the input on all genes, the same way for every tool. '
              : 'Medians are each tool\'s own and may not be comparable. '}
            “–” means the tool doesn't use or record that value. Flagged cells are still in the tool's output.
          </div>
          <ComparisonDetails comparison={group.comparison} />

          <div style={{ fontWeight: 600, margin: '10px 0 4px' }}>Summary</div>
          {summaryLoading && <div style={{ color: '#64748b' }}>Comparing the results…</div>}
          {!summaryLoading && summary?.summary && (
            <div>
              <ReactMarkdown remarkPlugins={[remarkGfm]}>{summary.summary}</ReactMarkdown>
              <div style={{ marginTop: '6px' }}>
                <strong>Recommended: </strong>
                {summary.recommended_tool || 'none of the four'}
                <span style={{ fontSize: '11px', color: '#94a3b8' }}> (a suggestion; choose the output for later steps as usual)</span>
              </div>
              {summary.reasons?.length > 0 && (
                <ul style={{ margin: '4px 0', paddingLeft: '18px' }}>{summary.reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
              )}
              {summary.caveats?.length > 0 && (
                <div style={{ fontSize: '12px', color: '#475569' }}>
                  <strong>Check before relying on it:</strong>
                  <ul style={{ margin: '2px 0', paddingLeft: '18px' }}>{summary.caveats.map((c, i) => <li key={i}>{c}</li>)}</ul>
                </div>
              )}
            </div>
          )}
          {!summaryLoading && summary && !summary.summary && (
            <div>
              <div style={{ color: '#b91c1c', fontSize: '12px' }}>No summary: {summary.unavailable}</div>
              <button onClick={askSummary} style={{ ...smallButton, marginTop: '6px' }}>Try again</button>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

export default QcGroupCard;
