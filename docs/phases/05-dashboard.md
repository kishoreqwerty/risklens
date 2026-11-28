# Analyst dashboard

Make transactions, evidence, and case review easy to inspect.

1. Build React + TypeScript views for overview, transactions, case queue, case details, and system health.

2. Connect real backend endpoints. Label synthetic data and simulated actions clearly.

3. Add analyst authentication and merchant/role authorization. Serve through a configured API base URL.

4. Implement confirm fraud, false positive, escalate, and close with allowed transitions and optimistic concurrency.

5. Write dispositions, audit entries, and feedback events atomically. Display case version, model/rule provenance and investigation failure status.

6. Add case questions and evidence links. Use SSE or bounded polling with reconnection behavior.

7. Test end-to-end with two merchants, concurrent reviewers, and incomplete investigations.

Finish by updating docs/STATUS.md with evidence and remaining limitations.
