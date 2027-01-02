import PropTypes from 'prop-types';
import './AgreementNote.css';

const PROBLEM = {
  hallucination: 'Not in what you typed',
  irrelevant: 'Generic filler',
  kr_en_register: 'Wrong language',
  ai_slop: 'Tone',
};

const HEADLINE = {
  waiting: 'Waiting for the judge',
  checking: 'The judge is checking this draft',
  needs_rewrite: 'The judge found a problem. Waiting for a rewrite',
  rewriting: 'Rewriting what the judge flagged',
  agreed: 'Writer and judge agree',
  not_agreed: 'Writer and judge did not agree',
  unchecked: 'Not checked by the judge',
};

const quotes = (items) => items.map((o, i) => (
  <li key={`${o.category}-${i}`}>
    <span className="agreement-kind">{PROBLEM[o.category] || o.category}:</span> “{o.quote}”
  </li>
));

/** What the writer/judge loop decided about one draft, and why. */
export function AgreementNote({ state }) {
  const { status, round, objections = [], notes = [], removed = [], error, check_only: checkOnly } = state;
  // Free text is checked once and never changed, so nobody tried to agree.
  const headline = checkOnly && status === 'not_agreed'
    ? 'The judge found a problem. Check it before you approve'
    : checkOnly && status === 'agreed' ? 'The judge found no problem' : HEADLINE[status] || status;
  const rewrites = status === 'agreed' && round > 0
    ? ` after ${round} rewrite${round === 1 ? '' : 's'}` : '';
  return (
    <div className={`agreement agreement--${status}`} role="status">
      <p className="agreement-headline">{headline}{rewrites}</p>
      {error && <p className="agreement-detail">{error}</p>}
      {status !== 'agreed' && objections.length > 0 && <ul>{quotes(objections)}</ul>}
      {removed.length > 0 && (
        <p className="agreement-detail">
          Removed the sentence with {removed.map((q) => `“${q}”`).join(', ')}
        </p>
      )}
      {notes.length > 0 && (
        <details>
          <summary>Tone suggestions ({notes.length})</summary>
          <ul>{quotes(notes)}</ul>
        </details>
      )}
    </div>
  );
}

const quoteList = PropTypes.arrayOf(PropTypes.shape({
  category: PropTypes.string, quote: PropTypes.string,
}));

AgreementNote.propTypes = {
  state: PropTypes.shape({
    status: PropTypes.string.isRequired,
    round: PropTypes.number,
    objections: quoteList,
    notes: quoteList,
    removed: PropTypes.arrayOf(PropTypes.string),
    error: PropTypes.string,
    check_only: PropTypes.bool,
  }).isRequired,
};
