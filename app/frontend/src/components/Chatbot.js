import React, { useRef, useState } from 'react';
import axios from 'axios';
import './Chatbot.css';

function Chatbot({ apiUrl }) {
  const [messages, setMessages] = useState([
    {
      id: 1,
      text: "Hello! I'm your genealogy assistant. I can help you trace African American ancestry through historical documents and records. Ask me about family connections, dates, locations, or specific people!",
      sender: 'bot',
      timestamp: new Date()
    }
  ]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [revisionDrafts, setRevisionDrafts] = useState({});
  const [reviewingMessageId, setReviewingMessageId] = useState(null);
  const researchRequestKeysRef = useRef(new Map());
  const approvalCommandKeysRef = useRef(new Map());

  const handleSendMessage = async (e) => {
    e.preventDefault();
    if (!input.trim()) return;

    const userMessage = {
      id: messages.length + 1,
      text: input,
      sender: 'user',
      timestamp: new Date()
    };

    setMessages(prev => [...prev, userMessage]);
    setInput('');
    setLoading(true);
    setError('');
    const requestText = input;
    let requestKey = researchRequestKeysRef.current.get(requestText);
    if (!requestKey) {
      requestKey = window.crypto.randomUUID();
      researchRequestKeysRef.current.set(requestText, requestKey);
    }

    try {
      const response = await axios.post(
        `${apiUrl}/queries/research`,
        { query: input, include_context: true },
        {
          timeout: 300000,
          headers: { 'Idempotency-Key': requestKey }
        }
      );
      researchRequestKeysRef.current.delete(requestText);

      const responseText = (response.data.response || response.data.answer || '').trim();
      const isPendingReview = response.data.status === 'pending_approval';
      const botMessage = {
        id: Date.now(),
        text:
          responseText ||
          "I couldn't generate an answer from the retrieved sources. Please try rephrasing your question.",
        sender: 'bot',
        timestamp: new Date(),
        sources: response.data.sources,
        responseTime: response.data.response_time_seconds,
        review: isPendingReview
          ? {
              pending: true,
              threadId: response.data.thread_id,
              approvalRound: response.data.approval_round || 0,
              verified: response.data.verified,
              note: response.data.verification_note
            }
          : null,
        workflowNotice: response.data.research_bypassed
          ? null
          : response.data.agent === false
          ? 'The agent workflow fell back to direct RAG; human review was not triggered.'
          : null
      };

      setMessages(prev => [...prev, botMessage]);
    } catch (err) {
      setError(`Error: ${err.response?.data?.detail || err.message}`);
    } finally {
      setLoading(false);
    }
  };

  const handleReviewDecision = async (message, decision) => {
    const feedback = (revisionDrafts[message.id] || '').trim();
    if (decision === 'revise' && !feedback) {
      setError('Please add a short note describing what should be revised.');
      return;
    }

    setReviewingMessageId(message.id);
    setLoading(true);
    setError('');
    const approvalRound = message.review.approvalRound || 0;
    const commandKey = `${message.review.threadId}:${approvalRound}`;
    let idempotencyKey = approvalCommandKeysRef.current.get(commandKey);
    if (!idempotencyKey) {
      idempotencyKey = window.crypto.randomUUID();
      approvalCommandKeysRef.current.set(commandKey, idempotencyKey);
    }
    try {
      const response = await axios.post(
        `${apiUrl}/queries/research/${encodeURIComponent(message.review.threadId)}/approve`,
        { feedback: decision === 'revise' ? feedback : '' },
        {
          params: { decision, approval_round: approvalRound },
          timeout: 300000,
          headers: { 'Idempotency-Key': idempotencyKey }
        }
      );
      approvalCommandKeysRef.current.delete(commandKey);
      const data = response.data;
      const stillNeedsReview = data.status === 'pending_approval';
      setMessages((previous) => previous.map((item) => item.id === message.id
        ? {
            ...item,
            text: (data.answer || data.response || item.text).trim(),
            sources: data.sources || item.sources,
            review: {
              pending: stillNeedsReview,
              threadId: data.thread_id || message.review.threadId,
              approvalRound: data.approval_round ?? approvalRound,
              verified: data.verified,
              note: data.verification_note,
              outcome: stillNeedsReview ? null : (data.approved ? 'approved' : 'completed')
            }
          }
        : item
      ));
      if (decision === 'revise') {
        setRevisionDrafts((previous) => ({ ...previous, [message.id]: '' }));
      }
    } catch (err) {
      setError(`Review error: ${err.response?.data?.detail || err.message}`);
    } finally {
      setLoading(false);
      setReviewingMessageId(null);
    }
  };

  const formatResponseTime = (seconds) => {
    if (seconds < 60) return `${seconds}s`;
    const mins = Math.floor(seconds / 60);
    const secs = (seconds % 60).toFixed(1);
    return `${mins}m ${secs}s`;
  };

  return (
    <div className="chatbot-container">
      <div className="chatbot-messages">
        {messages.map((message) => (
          <div key={message.id} className={`message message-${message.sender}`}>
            <div className="message-content">
              <p>{message.text}</p>

              {/* Response time */}
              {message.responseTime !== undefined && (
                <div className="response-time">
                  ⏱ Answered in {formatResponseTime(message.responseTime)}
                </div>
              )}

              {message.workflowNotice && (
                <div className="workflow-notice">{message.workflowNotice}</div>
              )}

              {message.review?.pending && (
                <section className="human-review-panel" aria-label="Human approval required">
                  <strong>Human review required</strong>
                  <p>
                    {message.review.verified === false
                      ? 'The citation check flagged this draft. Review it against the sources before approving.'
                      : 'Review this draft and its sources before approving it.'}
                  </p>
                  {message.review.note && (
                    <div className="verification-note">
                      <span>Verifier note:</span> {message.review.note}
                    </div>
                  )}
                  <label htmlFor={`revision-${message.id}`}>
                    Revision note (required if requesting changes)
                  </label>
                  <textarea
                    id={`revision-${message.id}`}
                    value={revisionDrafts[message.id] || ''}
                    onChange={(event) => setRevisionDrafts((previous) => ({
                      ...previous,
                      [message.id]: event.target.value
                    }))}
                    placeholder="For example: Include the specific duties listed in the cited passage."
                    disabled={loading}
                  />
                  <div className="human-review-actions">
                    <button
                      type="button"
                      className="review-approve-button"
                      onClick={() => handleReviewDecision(message, 'approve')}
                      disabled={loading}
                    >
                      {reviewingMessageId === message.id ? 'Submitting...' : 'Approve'}
                    </button>
                    <button
                      type="button"
                      className="review-revise-button"
                      onClick={() => handleReviewDecision(message, 'revise')}
                      disabled={loading || !(revisionDrafts[message.id] || '').trim()}
                    >
                      Request revision
                    </button>
                  </div>
                </section>
              )}

              {message.review?.outcome && (
                <div className={`review-outcome review-outcome-${message.review.outcome}`}>
                  {message.review.outcome === 'approved'
                    ? 'Approved by reviewer.'
                    : 'Review completed.'}
                </div>
              )}

              {/* Sources with footnote citations */}
              {message.sources && message.sources.length > 0 && (
                <div className="message-sources">
                  <strong>Sources:</strong>
                  {message.sources.map((source, idx) => (
                    <div key={idx} className="source-item">

                      {source.document_title && (
                        <div className="source-doc-block">
                          <span className="source-doc">
                            📄 {source.document_title}
                            {source.similarity_score && (
                              <span className="source-score">
                                {' '}({(source.similarity_score * 100).toFixed(1)}% match)
                              </span>
                            )}
                          </span>

                          {/* Show footnote citations if available */}
                          {source.footnotes && source.footnotes.length > 0 ? (
                            <div className="source-footnotes">
                              {source.footnotes.map((fn, fnIdx) => (
                                <div key={fnIdx} className="footnote-citation">
                                  <span className="footnote-number">[{fn.number}]</span>
                                  <span className="footnote-text">{fn.citation}</span>
                                </div>
                              ))}
                            </div>
                          ) : (
                            source.page_number && (
                              <span className="source-page"> — Page {source.page_number}</span>
                            )
                          )}
                        </div>
                      )}

                      {source.person_name && (
                        <span className="source-person">👤 {source.person_name}</span>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
            <span className="message-time">
              {message.timestamp.toLocaleTimeString()}
            </span>
          </div>
        ))}

        {loading && (
          <div className="message message-bot">
            <div className="message-content">
              <div className="typing-indicator">
                <span></span><span></span><span></span>
              </div>
              <p className="loading-text">Searching documents and generating response...</p>
            </div>
          </div>
        )}
      </div>

      {error && <div className="chatbot-error">{error}</div>}

      <form onSubmit={handleSendMessage} className="chatbot-form">
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="Ask about ancestry, people, family connections..."
          className="chatbot-input"
          disabled={loading}
        />
        <button
          type="submit"
          className="chatbot-send-button"
          disabled={loading || !input.trim()}
        >
          {loading ? 'Thinking...' : 'Send'}
        </button>
      </form>
    </div>
  );
}

export default Chatbot;
