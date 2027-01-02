import { useCallback, useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import { Button } from '../Button/Button';
import './LearningPanel.css';

const TITLE = { writer: 'Writer', judge: 'Judge' };
const KIND = {
  hallucination: 'Should have caught',
  irrelevant: 'Filler to catch',
  fine: 'Should have let through',
};

function Example({ role, item }) {
  if (role === 'judge') return <li><span className="lp-kind">{KIND[item.kind]}:</span> “{item.quote}”{item.brief && <> (you wrote: “{item.brief}”)</>}</li>;
  return (
    <li>
      <span className="lp-kind">Avoid:</span> “{item.quote}”
      {item.better && <><br /><span className="lp-kind">Better:</span> “{item.better}”</>}
    </li>
  );
}

function Result({ role, result }) {
  const { before: a, after: b } = result;
  const rows = role === 'judge'
    ? [['Mistakes caught', a.found, b.found, result.planted],
      ['Clean posts passed', a.passed, b.passed, result.clean],
      ['Your own examples right', a.yours, b.yours, result.examples],
      ...(result.titles_made_up
        ? [['Made-up titles caught', a.titles_found, b.titles_found, result.titles_made_up],
          ['True titles passed', a.titles_passed, b.titles_passed, result.titles_true]]
        : [])]
    : [['Quality score', a.score, b.score],
      ['Made-up claims removed (lower is better)', a.removed, b.removed],
      ...(a.unfixed == null ? [] : [['Rewrites that failed (lower is better)', a.unfixed, b.unfixed]]),
      ...(a.failed || b.failed ? [['Unreadable drafts (lower is better)', a.failed, b.failed]] : [])];
  return (
    <>
      <table className="lp-result">
        <thead><tr><th>Test</th><th>Now</th><th>With change</th></tr></thead>
        <tbody>
          {rows.map(([name, x, y, of]) => (
            <tr key={name}><td>{name}</td><td>{x}{of ? `/${of}` : ''}</td><td>{y}{of ? `/${of}` : ''}</td></tr>
          ))}
        </tbody>
      </table>
      {result.copied?.length > 0 && (
        <p className="lp-note">The writer copied the examples into new posts: “{result.copied[0]}”</p>
      )}
    </>
  );
}

/** What the reviews have taught each model, and the changes waiting for a decision. */
export function LearningPanel({ refreshKey, busy }) {
  const [state, setState] = useState(null);
  const [error, setError] = useState(null);

  const load = useCallback(() => fetch('/api/learning')
    .then((r) => (r.ok ? r.json() : null))
    .then((next) => next && setState(next)).catch(() => {}), []);

  useEffect(() => { load(); }, [load, refreshKey]);

  const testing = state?.test.lesson_id;
  useEffect(() => {
    if (!testing) return undefined;
    const timer = setInterval(load, 3000);
    return () => clearInterval(timer);
  }, [testing, load]);

  const act = async (action, id) => {
    setError(null);
    try {
      const response = await fetch(`/api/learning/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lesson_id: id }),
      });
      const data = await response.json();
      if (response.ok) setState(data);
      else { setError(data.error); load(); }
    } catch {
      setError('The app server did not answer.');
    }
  };

  if (!state) return null;
  const { needed, min_examples: minExamples, test } = state;

  return (
    <section className="learning" aria-label="Learned from your reviews">
      <h3 className="lp-title">Learned from your reviews</h3>
      {state.roles.map(({ role, reviews, examples, nothing_new: nothingNew, open, active }) => (
        <div className="lp-role" key={role}>
          <p className="lp-head">
            <b>{TITLE[role]}</b>{' '}
            {active ? `is using ${active.examples.length} examples from you.` : 'is not using any feedback yet.'}
            {active && <button type="button" className="lp-link" onClick={() => act('undo', active.id)}>Undo</button>}
          </p>

          {!open && (
            <p className="lp-note">
              {Math.min(reviews, needed)} of {needed} reviews before the next suggestion.
              {' '}{examples} usable example{examples === 1 ? '' : 's'}
              {examples < minExamples ? ` (needs ${minExamples}).` : '.'}
              {nothingNew && ' All of them were already suggested, so it is waiting for a new one.'}
            </p>
          )}

          {open && (
            <div className="lp-open">
              <p className="lp-note">Suggested change: add these examples to its instructions.</p>
              <ul>{open.examples.map((e) => <Example key={e.quote} role={role} item={e} />)}</ul>
              {open.result && <Result role={role} result={open.result} />}
              {testing === open.id ? (
                <p className="lp-actions" role="status">
                  Testing {test.done} of {test.total || '…'}. Generating will be slow until it ends.
                  <Button variant="secondary" size="small" onClick={() => act('stop', open.id)}>Stop</Button>
                </p>
              ) : (
                <div className="lp-actions">
                  {open.status === 'passed' && (
                    <Button size="small" onClick={() => act('use', open.id)}>Use this change</Button>
                  )}
                  {open.status === 'proposed' && (
                    <Button size="small" disabled={busy || Boolean(testing)} onClick={() => act('test', open.id)}>
                      Test it
                    </Button>
                  )}
                  <Button variant="secondary" size="small" onClick={() => act('discard', open.id)}>Discard</Button>
                  <span className="lp-note">
                    {open.status === 'proposed' && (role === 'judge'
                      ? 'Not in use yet. This test can take 20 minutes or more; you can stop and resume it.'
                      : 'Not in use yet. This test takes a few minutes.')}
                    {open.status === 'passed' && 'Passed: no worse than now.'}
                    {open.status === 'failed' && 'Failed: worse than now, so it can’t be used. Discard it to get new suggestions.'}
                  </span>
                </div>
              )}
            </div>
          )}
        </div>
      ))}
      {(error || test.error) && <p className="lp-error" role="alert">{error || `The test stopped: ${test.error}`}</p>}
    </section>
  );
}

Example.propTypes = { role: PropTypes.string.isRequired, item: PropTypes.object.isRequired };
Result.propTypes = { role: PropTypes.string.isRequired, result: PropTypes.object.isRequired };
LearningPanel.propTypes = { refreshKey: PropTypes.number, busy: PropTypes.bool };
