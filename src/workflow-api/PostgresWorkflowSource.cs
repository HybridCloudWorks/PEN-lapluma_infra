using System.Collections.Concurrent;
using System.Data;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Npgsql;
using NpgsqlTypes;

namespace Foliocliq.WorkflowApi;

/// <summary>
/// PostgreSQL 16 implementation of IWorkflowSource (INF-10).
/// Replaces in-memory/fixture-only storage with durable Cloud SQL PostgreSQL persistence.
/// Enforces transaction boundaries, idempotency key checks, relational constraints,
/// and per-person trust boundaries.
///
/// Tenant isolation (INF-26): every statement that reads or changes client or case data is
/// filtered by the caller's tenant (<c>tenant_id = $n</c>, bound from <see cref="WorkflowTenant"/>),
/// including the idempotency lookup and the in-process replay caches. A row that belongs to
/// another tenant is never returned and never changed; to the caller it does not exist.
/// </summary>
public sealed class PostgresWorkflowSource(NpgsqlDataSource dataSource) : IWorkflowSource
{
    /// <summary>The unique constraint PostgreSQL names for <c>client_folder.idempotency_key</c>.</summary>
    private const string FolderIdempotencyConstraint = "client_folder_idempotency_key_key";

    private readonly ConcurrentDictionary<string, (string PayloadHash, SectionCommit Result)> pgCommittedSections = new(StringComparer.OrdinalIgnoreCase);
    private readonly ConcurrentDictionary<string, ConcurrentDictionary<string, int>> pgSectionRevisions = new(StringComparer.OrdinalIgnoreCase);

    public Task<AuthenticatedContext> GetSessionContextAsync(
        string userId, CancellationToken cancellationToken)
    {
        return Task.FromResult(new AuthenticatedContext(
            userId,
            "WORKFORCE-POSTGRES",
            ["WORKFORCE"],
            ["PREPARER"],
            ["viewClientDirectory", "createClient", "prepareCase", "viewProofMap", "runGuidedFinish", "manageEvidenceRelay"],
            false));
    }

    public async Task CheckReadinessAsync(CancellationToken cancellationToken)
    {
        // Touches the schema, not a tenant's rows: LIMIT 0 returns nothing, but fails if the
        // connection, the database, or the table is not there.
        const string sql = "SELECT 1 FROM workflow.client_folder LIMIT 0;";
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var command = new NpgsqlCommand(sql, connection);
        await using var reader = await command.ExecuteReaderAsync(cancellationToken);
    }

    public async Task<ClientDirectoryPage> ListClientsAsync(
        string tenantId, string? query, string? cursor, CancellationToken cancellationToken)
    {
        if (cursor is not null)
        {
            return new ClientDirectoryPage([], null);
        }

        const string sql = """
            SELECT  f.id, f.display_label,
                    COUNT(DISTINCT p.id) AS person_count,
                    COUNT(DISTINCT u.id) AS doc_count,
                    c.id AS case_id, c.collection_id, c.state AS case_state
            FROM    workflow.client_folder f
            LEFT JOIN workflow.folder_person p ON p.folder_id = f.id
            LEFT JOIN workflow.upload_session u ON u.folder_id = f.id AND u.tenant_id = f.tenant_id
            LEFT JOIN workflow.case_workspace c ON c.folder_id = f.id AND c.tenant_id = f.tenant_id
            WHERE   f.tenant_id = $1
              AND   ($2::text IS NULL OR f.display_label ILIKE '%' || $2 || '%')
            GROUP BY f.id, f.display_label, f.created_at, c.id, c.collection_id, c.state
            ORDER BY f.created_at DESC, f.id;
            """;

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var command = new NpgsqlCommand(sql, connection);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, (object?)query ?? DBNull.Value);

        await using var reader = await command.ExecuteReaderAsync(cancellationToken);
        var entries = new List<ClientDirectoryEntry>();

        while (await reader.ReadAsync(cancellationToken))
        {
            var folderId = reader.GetString(0);
            var displayLabel = reader.GetString(1);
            var personCount = Convert.ToInt32(reader.GetInt64(2));
            var docCount = Convert.ToInt32(reader.GetInt64(3));

            CaseSummary? primaryCase = null;
            if (!reader.IsDBNull(4))
            {
                var caseId = reader.GetString(4);
                var collectionId = reader.GetString(5);
                var caseState = reader.GetString(6);

                primaryCase = new CaseSummary(
                    caseId,
                    folderId,
                    collectionId,
                    "Client Filing Package",
                    caseState,
                    new ProgressCounters(0, 10, docCount, 5, 0, 0),
                    []);
            }

            entries.Add(new ClientDirectoryEntry(
                folderId,
                displayLabel,
                Math.Max(personCount, 1),
                docCount,
                primaryCase,
                0));
        }

        return new ClientDirectoryPage(entries.ToArray(), null);
    }

    public async Task<CreateClientOutcome> CreateClientAsync(
        string tenantId, string idempotencyKey, CreateClientRequest request, CancellationToken cancellationToken)
    {
        var displayLabel = request.DisplayLabel!;
        var payloadHash = Convert.ToHexStringLower(
            SHA256.HashData(Encoding.UTF8.GetBytes(displayLabel)));

        // 1. Check idempotency registration — in the caller's tenant only, so a key another
        // tenant used never replays that tenant's folder.
        if (await FindIdempotentFolderAsync(tenantId, idempotencyKey, payloadHash, cancellationToken) is { } prior)
        {
            return prior;
        }

        try
        {
            return await InsertClientFolderAsync(tenantId, idempotencyKey, displayLabel, payloadHash, cancellationToken);
        }
        catch (PostgresException error) when (
            error.SqlState == PostgresErrorCodes.UniqueViolation
            && error.ConstraintName == FolderIdempotencyConstraint)
        {
            // The key is unique across all tenants. Either a concurrent request in this tenant
            // inserted it first (replay or conflict, decided by the payload), or another tenant
            // holds it — a conflict that reveals nothing about that tenant's folder.
            return await FindIdempotentFolderAsync(tenantId, idempotencyKey, payloadHash, cancellationToken)
                ?? new CreateClientOutcome(
                    IdempotencyOutcome.Conflict, new ClientDirectoryEntry(string.Empty, string.Empty, 0, 0, null, 0));
        }
    }

    private async Task<CreateClientOutcome?> FindIdempotentFolderAsync(
        string tenantId, string idempotencyKey, string payloadHash, CancellationToken cancellationToken)
    {
        const string checkSql = """
            SELECT id, display_label, payload_hash
            FROM   workflow.client_folder
            WHERE  idempotency_key = $1
              AND  tenant_id = $2;
            """;

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var checkCmd = new NpgsqlCommand(checkSql, connection);
        checkCmd.Parameters.AddWithValue(NpgsqlDbType.Text, idempotencyKey);
        checkCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await checkCmd.ExecuteReaderAsync(cancellationToken);
        if (!await reader.ReadAsync(cancellationToken))
        {
            return null;
        }

        var existingEntry = new ClientDirectoryEntry(reader.GetString(0), reader.GetString(1), 1, 0, null, 0);
        var existingHash = reader.IsDBNull(2) ? "" : reader.GetString(2).Trim();
        return new CreateClientOutcome(
            string.Equals(existingHash, payloadHash, StringComparison.Ordinal)
                ? IdempotencyOutcome.Replayed
                : IdempotencyOutcome.Conflict,
            existingEntry);
    }

    private async Task<CreateClientOutcome> InsertClientFolderAsync(
        string tenantId, string idempotencyKey, string displayLabel, string payloadHash, CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var tx = await connection.BeginTransactionAsync(IsolationLevel.ReadCommitted, cancellationToken);

        // 2. Insert new client folder
        var folderId = $"folder-{Guid.NewGuid():N}"[..24];
        const string insertFolderSql = """
            INSERT INTO workflow.client_folder (
                id, tenant_id, display_label, idempotency_key, payload_hash, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP);
            """;

        await using (var insertCmd = new NpgsqlCommand(insertFolderSql, connection, tx))
        {
            insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, folderId);
            insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
            insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, displayLabel);
            insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, idempotencyKey);
            insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, payloadHash);
            await insertCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        // 3. Create initial primary person (per-person trust boundary)
        const string insertPersonSql = """
            INSERT INTO workflow.folder_person (
                id, folder_id, display_label, is_minor, holds_own_credential, created_at
            )
            VALUES ($1, $2, $3, FALSE, FALSE, CURRENT_TIMESTAMP);
            """;

        await using (var personCmd = new NpgsqlCommand(insertPersonSql, connection, tx))
        {
            personCmd.Parameters.AddWithValue(NpgsqlDbType.Text, $"person-{Guid.NewGuid():N}"[..24]);
            personCmd.Parameters.AddWithValue(NpgsqlDbType.Text, folderId);
            personCmd.Parameters.AddWithValue(NpgsqlDbType.Text, displayLabel);
            await personCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        // 4. Record outbox event for reliable Pub/Sub dispatch
        const string outboxSql = """
            INSERT INTO workflow.outbox_event (
                aggregate_type, aggregate_id, event_type, payload, published
            )
            VALUES ('client_folder', $1, 'folder_created', $2::jsonb, FALSE);
            """;

        await using (var outboxCmd = new NpgsqlCommand(outboxSql, connection, tx))
        {
            outboxCmd.Parameters.AddWithValue(NpgsqlDbType.Text, folderId);
            outboxCmd.Parameters.AddWithValue(
                NpgsqlDbType.Text, JsonSerializer.Serialize(new { folderId, tenantId, displayLabel }));
            await outboxCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        await tx.CommitAsync(cancellationToken);

        var createdEntry = new ClientDirectoryEntry(folderId, displayLabel, 1, 0, null, 0);
        return new CreateClientOutcome(IdempotencyOutcome.Created, createdEntry);
    }

    public async Task<CaseWorkspace?> GetCaseWorkspaceAsync(string tenantId, string caseId, CancellationToken cancellationToken)
    {
        const string sql = """
            SELECT  c.id, c.folder_id, c.collection_id, c.state,
                    c.preparer_user_id, c.reviewer_user_id, c.approver_user_id,
                    f.display_label
            FROM    workflow.case_workspace c
            JOIN    workflow.client_folder f ON f.id = c.folder_id AND f.tenant_id = c.tenant_id
            WHERE   c.id = $1
              AND   c.tenant_id = $2;
            """;

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var command = new NpgsqlCommand(sql, connection);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);

        await using var reader = await command.ExecuteReaderAsync(cancellationToken);
        if (!await reader.ReadAsync(cancellationToken))
        {
            return null;
        }

        var cid = reader.GetString(0);
        var fid = reader.GetString(1);
        var colId = reader.GetString(2);
        var state = reader.GetString(3);
        var prepId = reader.IsDBNull(4) ? null : reader.GetString(4);
        var revId = reader.IsDBNull(5) ? null : reader.GetString(5);
        var appId = reader.IsDBNull(6) ? null : reader.GetString(6);
        var folderLabel = reader.GetString(7);

        await reader.CloseAsync();

        // Load pinned blueprints for drift protection
        const string pinnedSql = """
            SELECT blueprint_id, pinned_blueprint_revision, drift_detected
            FROM   workflow.case_pinned_blueprint
            WHERE  case_id = $1;
            """;

        var pinnedForms = new List<PinnedForm>();
        await using (var pinCmd = new NpgsqlCommand(pinnedSql, connection))
        {
            pinCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
            await using var pinReader = await pinCmd.ExecuteReaderAsync(cancellationToken);
            while (await pinReader.ReadAsync(cancellationToken))
            {
                pinnedForms.Add(new PinnedForm(
                    pinReader.GetString(0),
                    DateTimeOffset.UtcNow,
                    new string('0', 64),
                    "ACROFORM",
                    pinReader.GetBoolean(2)));
            }
        }

        var summary = new CaseSummary(
            cid, fid, colId, "Active Client Case", state,
            new ProgressCounters(5, 20, 2, 4, 0, 0),
            pinnedForms);

        var clientEntry = new ClientDirectoryEntry(fid, folderLabel, 1, 0, summary, 0);
        var assignments = new CaseAssignments(prepId, revId, appId);

        return new CaseWorkspace(clientEntry, summary, assignments, [], []);
    }

    public async Task<IReadOnlyList<ReviewQueueItem>> GetReviewQueueAsync(string tenantId, CancellationToken cancellationToken)
    {
        const string sql = """
            SELECT  c.id, c.folder_id, c.collection_id, c.state, f.display_label
            FROM    workflow.case_workspace c
            JOIN    workflow.client_folder f ON f.id = c.folder_id AND f.tenant_id = c.tenant_id
            WHERE   c.tenant_id = $1
              AND   c.state IN ('IN_REVIEW', 'READY_FOR_APPROVAL', 'CHANGES_REQUESTED', 'VALIDATING');
            """;

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var command = new NpgsqlCommand(sql, connection);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await command.ExecuteReaderAsync(cancellationToken);

        var queue = new List<ReviewQueueItem>();
        while (await reader.ReadAsync(cancellationToken))
        {
            var cid = reader.GetString(0);
            var fid = reader.GetString(1);
            var colId = reader.GetString(2);
            var state = reader.GetString(3);
            var label = reader.GetString(4);

            var summary = new CaseSummary(
                cid, fid, colId, "Active Client Case", state,
                new ProgressCounters(5, 20, 2, 4, 0, 0), []);
            queue.Add(new ReviewQueueItem(label, summary, 2, 0));
        }

        return queue;
    }

    public async Task<RecordReviewDecisionOutcome> RecordReviewDecisionAsync(
        string tenantId, string caseId, string reviewerId, ReviewDecisionRequest request, string idempotencyKey, CancellationToken cancellationToken)
    {
        var outcome = request.Outcome?.ToUpperInvariant();
        if (outcome is not ("CHANGES_REQUESTED" or "READY_FOR_APPROVAL"))
        {
            return new RecordReviewDecisionOutcome(ReviewDecisionStatus.InvalidState);
        }

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var tx = await connection.BeginTransactionAsync(IsolationLevel.ReadCommitted, cancellationToken);

        const string selectSql = "SELECT state FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2 FOR UPDATE;";
        await using var selectCmd = new NpgsqlCommand(selectSql, connection, tx);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        var currentStateObj = await selectCmd.ExecuteScalarAsync(cancellationToken);

        if (currentStateObj is null)
        {
            return new RecordReviewDecisionOutcome(ReviewDecisionStatus.NotFound);
        }

        var currentState = (string)currentStateObj;
        if (!string.Equals(currentState, "IN_REVIEW", StringComparison.OrdinalIgnoreCase) &&
            !string.Equals(currentState, "CHANGES_REQUESTED", StringComparison.OrdinalIgnoreCase))
        {
            return new RecordReviewDecisionOutcome(ReviewDecisionStatus.InvalidState);
        }

        var newState = outcome == "READY_FOR_APPROVAL" ? "READY_FOR_APPROVAL" : "CHANGES_REQUESTED";
        const string updateSql = "UPDATE workflow.case_workspace SET state = $1, updated_at = CURRENT_TIMESTAMP WHERE id = $2 AND tenant_id = $3;";
        await using var updateCmd = new NpgsqlCommand(updateSql, connection, tx);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, newState);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await updateCmd.ExecuteNonQueryAsync(cancellationToken);

        const string outboxSql = """
            INSERT INTO workflow.outbox_event (aggregate_type, aggregate_id, event_type, payload, published)
            VALUES ('case', $1, 'review_decided', $2::jsonb, FALSE);
            """;
        await using var outboxCmd = new NpgsqlCommand(outboxSql, connection, tx);
        outboxCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        outboxCmd.Parameters.AddWithValue(NpgsqlDbType.Text, JsonSerializer.Serialize(new { reviewerId, outcome }));
        await outboxCmd.ExecuteNonQueryAsync(cancellationToken);

        await tx.CommitAsync(cancellationToken);

        var decision = new ReviewDecision(caseId, reviewerId, outcome, request.Note, DateTimeOffset.UtcNow);
        return new RecordReviewDecisionOutcome(ReviewDecisionStatus.Success, decision);
    }

    public async Task<CreateDraftPreviewOutcome> CreateDraftPreviewAsync(
        string tenantId, string caseId, CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        const string selectSql = "SELECT state FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2;";
        await using var selectCmd = new NpgsqlCommand(selectSql, connection);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        var stateObj = await selectCmd.ExecuteScalarAsync(cancellationToken);

        if (stateObj is null)
        {
            return new CreateDraftPreviewOutcome(DraftPreviewStatus.NotFound);
        }

        var state = (string)stateObj;
        var previewableStates = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "IN_REVIEW", "READY_FOR_APPROVAL", "APPROVED", "CHANGES_REQUESTED"
        };
        if (!previewableStates.Contains(state))
        {
            return new CreateDraftPreviewOutcome(DraftPreviewStatus.InvalidState);
        }

        var valueSetHash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes($"values-{caseId}")));
        var editionSetHash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes("pinned-form-I-130-rev-0")));

        var preview = new DraftFormPreview(
            caseId, "DRAFT — NOT FOR FILING", 8, valueSetHash, editionSetHash, DateTimeOffset.UtcNow.AddMinutes(10));
        return new CreateDraftPreviewOutcome(DraftPreviewStatus.Success, preview);
    }

    public async Task<CreateStepUpChallengeOutcome> CreateStepUpChallengeAsync(
        string tenantId, string caseId, string userId, CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        const string selectSql = "SELECT 1 FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2;";
        await using var selectCmd = new NpgsqlCommand(selectSql, connection);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        var exists = await selectCmd.ExecuteScalarAsync(cancellationToken);

        if (exists is null)
        {
            return new CreateStepUpChallengeOutcome(StepUpChallengeStatus.NotFound);
        }

        var token = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
        var challenge = new StepUpChallenge(caseId, token, DateTimeOffset.UtcNow.AddMinutes(5));
        return new CreateStepUpChallengeOutcome(StepUpChallengeStatus.Success, challenge);
    }

    public async Task<ApproveCaseOutcome> ApproveCaseAsync(
        string tenantId, string caseId, string approverId, CaseApprovalRequest request, string idempotencyKey, CancellationToken cancellationToken)
    {
        if (!request.Attested || string.IsNullOrWhiteSpace(request.StepUpChallenge))
        {
            return new ApproveCaseOutcome(ApproveCaseStatus.StepUpRequired);
        }

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var tx = await connection.BeginTransactionAsync(IsolationLevel.ReadCommitted, cancellationToken);

        const string caseSql = "SELECT state, preparer_user_id, reviewer_user_id FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2 FOR UPDATE;";
        await using var caseCmd = new NpgsqlCommand(caseSql, connection, tx);
        caseCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        caseCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await caseCmd.ExecuteReaderAsync(cancellationToken);

        if (!await reader.ReadAsync(cancellationToken))
        {
            return new ApproveCaseOutcome(ApproveCaseStatus.NotFound);
        }

        var state = reader.GetString(0);
        var prepId = reader.IsDBNull(1) ? null : reader.GetString(1);
        var revId = reader.IsDBNull(2) ? null : reader.GetString(2);
        await reader.CloseAsync();

        if (!string.Equals(state, "READY_FOR_APPROVAL", StringComparison.OrdinalIgnoreCase))
        {
            return new ApproveCaseOutcome(ApproveCaseStatus.InvalidState);
        }

        if (!WorkflowPolicy.CanApprove(prepId, revId, approverId))
        {
            return new ApproveCaseOutcome(ApproveCaseStatus.SeparationOfDutiesViolation);
        }

        var currentValuesHash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes($"values-{caseId}")));
        var currentEditionHash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes("pinned-form-I-130-rev-0")));

        if (request.Preview is null ||
            !string.Equals(request.Preview.ValueSetHash, currentValuesHash, StringComparison.Ordinal) ||
            !string.Equals(request.Preview.EditionSetHash, currentEditionHash, StringComparison.Ordinal))
        {
            return new ApproveCaseOutcome(ApproveCaseStatus.StalePreview);
        }

        const string insertAppSql = """
            INSERT INTO workflow.case_approval (case_id, approved_by_user_id, approval_kind, approved_at, is_invalidated)
            VALUES ($1, $2, 'FINAL_SIGN_OFF', CURRENT_TIMESTAMP, FALSE);
            """;
        await using var insertCmd = new NpgsqlCommand(insertAppSql, connection, tx);
        insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        insertCmd.Parameters.AddWithValue(NpgsqlDbType.Text, approverId);
        await insertCmd.ExecuteNonQueryAsync(cancellationToken);

        const string updateCaseSql = "UPDATE workflow.case_workspace SET state = 'APPROVED', approver_user_id = $1, updated_at = CURRENT_TIMESTAMP WHERE id = $2 AND tenant_id = $3;";
        await using var updateCmd = new NpgsqlCommand(updateCaseSql, connection, tx);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, approverId);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await updateCmd.ExecuteNonQueryAsync(cancellationToken);

        await tx.CommitAsync(cancellationToken);

        var record = new ApprovalRecord(caseId, approverId, currentValuesHash, currentEditionHash, DateTimeOffset.UtcNow, Valid: true);
        return new ApproveCaseOutcome(ApproveCaseStatus.Success, record);
    }

    public async Task<IReadOnlyList<CaseHistoryEvent>> GetCaseHistoryAsync(
        string tenantId, string caseId, CancellationToken cancellationToken)
    {
        // The outbox has no tenant column; its case events are reached through the case, which
        // must belong to the caller's tenant.
        const string sql = """
            SELECT e.event_type, e.created_at, e.payload::text
            FROM workflow.outbox_event e
            JOIN workflow.case_workspace c ON c.id = e.aggregate_id
            WHERE e.aggregate_type = 'case' AND e.aggregate_id = $1 AND c.tenant_id = $2
            ORDER BY e.created_at DESC;
            """;

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var command = new NpgsqlCommand(sql, connection);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        command.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await command.ExecuteReaderAsync(cancellationToken);

        var events = new List<CaseHistoryEvent>();
        while (await reader.ReadAsync(cancellationToken))
        {
            var eventType = reader.GetString(0);
            var createdAt = reader.GetFieldValue<DateTimeOffset>(1);
            var payload = reader.GetString(2);
            events.Add(new CaseHistoryEvent(Guid.NewGuid(), createdAt, "system", eventType, payload));
        }

        return events;
    }

    public async Task<CommitSectionOutcome> CommitSectionAsync(
        string tenantId, string caseId, string sectionId, int baseRevision, Dictionary<string, string> values, string userId, string idempotencyKey, CancellationToken cancellationToken)
    {
        var payloadString = $"{caseId}:{sectionId}:{baseRevision}:{string.Join(";", values.OrderBy(kv => kv.Key).Select(kv => $"{kv.Key}={kv.Value}"))}";
        var payloadHash = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(payloadString)));

        // The replay caches are keyed by tenant too: the same key or case ID from another tenant
        // must never replay this tenant's result.
        var commitKey = TenantKey(tenantId, idempotencyKey);
        if (!string.IsNullOrWhiteSpace(idempotencyKey) && pgCommittedSections.TryGetValue(commitKey, out var existingCommit))
        {
            if (!string.Equals(existingCommit.PayloadHash, payloadHash, StringComparison.Ordinal))
            {
                return new CommitSectionOutcome(CommitSectionStatus.Conflict);
            }
            return new CommitSectionOutcome(CommitSectionStatus.Success, existingCommit.Result);
        }

        var revMap = pgSectionRevisions.GetOrAdd(TenantKey(tenantId, caseId), _ => new ConcurrentDictionary<string, int>(StringComparer.OrdinalIgnoreCase));
        var currentRev = revMap.GetValueOrDefault(sectionId, 1);

        if (baseRevision != currentRev)
        {
            return new CommitSectionOutcome(CommitSectionStatus.VersionConflict);
        }

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        await using var tx = await connection.BeginTransactionAsync(IsolationLevel.ReadCommitted, cancellationToken);

        const string caseSql = "SELECT state FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2 FOR UPDATE;";
        await using var caseCmd = new NpgsqlCommand(caseSql, connection, tx);
        caseCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        caseCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        var stateObj = await caseCmd.ExecuteScalarAsync(cancellationToken);

        if (stateObj is null)
        {
            return new CommitSectionOutcome(CommitSectionStatus.NotFound);
        }

        var state = (string)stateObj;
        var reopen = state is "IN_REVIEW" or "CHANGES_REQUESTED" or "READY_FOR_APPROVAL";
        var invalidate = state is "APPROVED" or "GENERATED";

        const string upsertValueSql = """
            INSERT INTO workflow.case_field_value (
                case_id, canonical_path, raw_value, confirmed_value, is_human_confirmed,
                confirmed_by_user_id, confirmed_at, source_kind, updated_at
            )
            VALUES ($1, $2, $3, $4, TRUE, $5, CURRENT_TIMESTAMP, 'MANUAL_ENTRY', CURRENT_TIMESTAMP)
            ON CONFLICT (case_id, canonical_path) DO UPDATE SET
                raw_value = EXCLUDED.raw_value,
                confirmed_value = EXCLUDED.confirmed_value,
                is_human_confirmed = TRUE,
                confirmed_by_user_id = EXCLUDED.confirmed_by_user_id,
                confirmed_at = CURRENT_TIMESTAMP,
                source_kind = 'MANUAL_ENTRY',
                updated_at = CURRENT_TIMESTAMP;
            """;

        foreach (var (canonicalPath, val) in values)
        {
            await using var valCmd = new NpgsqlCommand(upsertValueSql, connection, tx);
            valCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
            valCmd.Parameters.AddWithValue(NpgsqlDbType.Text, canonicalPath);
            valCmd.Parameters.AddWithValue(NpgsqlDbType.Text, (object?)val ?? DBNull.Value);
            valCmd.Parameters.AddWithValue(NpgsqlDbType.Text, (object?)val ?? DBNull.Value);
            valCmd.Parameters.AddWithValue(NpgsqlDbType.Text, userId);
            await valCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        if (invalidate)
        {
            const string invalidateSql = """
                UPDATE workflow.case_approval
                SET is_invalidated = TRUE, invalidated_at = CURRENT_TIMESTAMP, invalidation_reason = 'FIELD_VALUE_UPDATED'
                WHERE case_id = $1 AND is_invalidated = FALSE;
                """;
            await using var invCmd = new NpgsqlCommand(invalidateSql, connection, tx);
            invCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
            await invCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        if (reopen || invalidate)
        {
            const string updateStateSql = "UPDATE workflow.case_workspace SET state = 'IN_PROGRESS', updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND tenant_id = $2;";
            await using var stateCmd = new NpgsqlCommand(updateStateSql, connection, tx);
            stateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
            stateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
            await stateCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        var newRev = baseRevision + 1;
        const string outboxSql = """
            INSERT INTO workflow.outbox_event (
                aggregate_type, aggregate_id, event_type, payload, published, created_at
            )
            VALUES ('case', $1, 'SECTION_COMMITTED', $2::jsonb, FALSE, CURRENT_TIMESTAMP);
            """;
        var outboxPayload = System.Text.Json.JsonSerializer.Serialize(new
        {
            caseId,
            sectionId,
            revision = newRev,
            reopenedReview = reopen,
            invalidatedApproval = invalidate,
            committedBy = userId,
            fieldCount = values.Count,
            summary = $"Canonical values committed from {sectionId}"
        });
        await using var outboxCmd = new NpgsqlCommand(outboxSql, connection, tx);
        outboxCmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        outboxCmd.Parameters.AddWithValue(NpgsqlDbType.Json, outboxPayload);
        await outboxCmd.ExecuteNonQueryAsync(cancellationToken);

        await tx.CommitAsync(cancellationToken);
        revMap[sectionId] = newRev;

        var section = new FormSection(sectionId, "Identity and contact information", "I-130", newRev);
        var result = new SectionCommit(section, reopen, invalidate);

        if (!string.IsNullOrWhiteSpace(idempotencyKey))
        {
            pgCommittedSections[commitKey] = (payloadHash, result);
        }

        return new CommitSectionOutcome(CommitSectionStatus.Success, result);
    }

    public async Task<PackageGenerationOutcome> RequestPackageGenerationAsync(
        string tenantId, string caseId, string userId, string idempotencyKey, CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        const string sql = """
            SELECT c.state,
                   EXISTS(SELECT 1 FROM workflow.case_approval a WHERE a.case_id = c.id AND a.is_invalidated = FALSE) AS has_valid_approval,
                   EXISTS(SELECT 1 FROM workflow.case_pinned_blueprint p WHERE p.case_id = c.id AND p.drift_detected = TRUE) AS has_drift
            FROM workflow.case_workspace c
            WHERE c.id = $1 AND c.tenant_id = $2;
            """;

        await using var cmd = new NpgsqlCommand(sql, connection);
        cmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        cmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await cmd.ExecuteReaderAsync(cancellationToken);

        if (!await reader.ReadAsync(cancellationToken))
        {
            return new PackageGenerationOutcome(PackageGenerationStatus.NotFound);
        }

        var state = reader.GetString(0);
        var hasValidApproval = reader.GetBoolean(1);
        var hasDrift = reader.GetBoolean(2);
        await reader.CloseAsync();

        if (hasDrift)
        {
            return new PackageGenerationOutcome(PackageGenerationStatus.EditionDrift);
        }

        if (!string.Equals(state, "APPROVED", StringComparison.OrdinalIgnoreCase))
        {
            return new PackageGenerationOutcome(PackageGenerationStatus.InvalidState);
        }

        if (!hasValidApproval)
        {
            return new PackageGenerationOutcome(PackageGenerationStatus.ApprovalInvalidated);
        }

        var expiresAt = DateTimeOffset.UtcNow.AddMinutes(15);
        var downloadUrl = new Uri($"https://storage.googleapis.com/foliocliq-documents-pilot/packages/pkg-{caseId}.pdf?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Expires=900");
        var grant = new ScopedDownloadGrant(
            $"pkg-{caseId}",
            caseId,
            downloadUrl,
            expiresAt,
            Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes($"package:pkg-{caseId}"))),
            1048576);

        var pkg = new GeneratedPackage(
            $"pkg-{caseId}", caseId, DateTimeOffset.UtcNow,
            new VerificationReport(true, 12, 0),
            new PreparerAttribution("Foliocliq Legal Clinic", "VERIFIED", "ACCREDITED_REPRESENTATIVE"),
            [new PDFOutput($"out-{caseId}-1", "FILLED_FORM", "ACROFORM_FILLED", "I-130", new DateTimeOffset(2026, 8, 2, 0, 0, 0, TimeSpan.Zero), 12, 1)],
            new FilingChecklist(53500, "USCIS Phoenix Lockbox", [new SignaturePoint("I-130", "Part 8. Petitioner's Signature")], "8 CFR 204.1(a)(1)"),
            grant,
            "val-hash",
            "edition-hash",
            $"app-{caseId}");

        return new PackageGenerationOutcome(PackageGenerationStatus.Success, pkg);
    }

    public async Task<PackageDownloadOutcome> GetPackageDownloadAsync(
        string tenantId, string caseId, string packageId, string userId, CancellationToken cancellationToken)
    {
        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        const string sql = """
            SELECT c.state,
                   EXISTS(SELECT 1 FROM workflow.case_approval a WHERE a.case_id = c.id AND a.is_invalidated = FALSE) AS has_valid_approval
            FROM workflow.case_workspace c
            WHERE c.id = $1 AND c.tenant_id = $2;
            """;
        await using var cmd = new NpgsqlCommand(sql, connection);
        cmd.Parameters.AddWithValue(NpgsqlDbType.Text, caseId);
        cmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        await using var reader = await cmd.ExecuteReaderAsync(cancellationToken);

        if (!await reader.ReadAsync(cancellationToken))
        {
            return new PackageDownloadOutcome(PackageDownloadStatus.NotFound);
        }

        var state = reader.GetString(0);
        var hasValidApproval = reader.GetBoolean(1);
        await reader.CloseAsync();

        if (!hasValidApproval)
        {
            return new PackageDownloadOutcome(PackageDownloadStatus.ApprovalInvalidated);
        }

        if (!string.Equals(state, "GENERATED", StringComparison.OrdinalIgnoreCase) &&
            !string.Equals(state, "APPROVED", StringComparison.OrdinalIgnoreCase) &&
            !string.Equals(state, "DELIVERED", StringComparison.OrdinalIgnoreCase))
        {
            return new PackageDownloadOutcome(PackageDownloadStatus.NotReady);
        }

        var expiresAt = DateTimeOffset.UtcNow.AddMinutes(15);
        var downloadUrl = new Uri($"https://storage.googleapis.com/foliocliq-documents-pilot/packages/{packageId}.pdf?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Expires=900");
        var grant = new ScopedDownloadGrant(
            packageId,
            caseId,
            downloadUrl,
            expiresAt,
            Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes($"package:{packageId}"))),
            1048576);

        return new PackageDownloadOutcome(PackageDownloadStatus.Success, grant);
    }

    private readonly ConcurrentDictionary<string, WorkflowEventReceipt> pgProcessedEvents = new(StringComparer.OrdinalIgnoreCase);

    public async Task<WorkflowEventOutcome> ProcessWorkflowEventAsync(
        string tenantId, PubSubWorkflowEvent workflowEvent, string idempotencyKey, CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(workflowEvent.EventId) || string.IsNullOrWhiteSpace(workflowEvent.CaseId))
        {
            return new WorkflowEventOutcome(WorkflowEventProcessingStatus.BadPayload);
        }

        var eventKey = TenantKey(tenantId, workflowEvent.EventId);
        if (pgProcessedEvents.TryGetValue(eventKey, out var existingReceipt))
        {
            return new WorkflowEventOutcome(
                WorkflowEventProcessingStatus.DuplicateIgnored,
                existingReceipt with { Status = "DUPLICATE_IGNORED" });
        }

        await using var connection = await dataSource.OpenConnectionAsync(cancellationToken);
        const string selectSql = "SELECT state FROM workflow.case_workspace WHERE id = $1 AND tenant_id = $2;";
        await using var selectCmd = new NpgsqlCommand(selectSql, connection);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, workflowEvent.CaseId);
        selectCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
        var stateObj = await selectCmd.ExecuteScalarAsync(cancellationToken);

        var currentState = stateObj as string ?? "COLLECTING";
        var isAdvanced = currentState is "APPROVED" or "GENERATED" or "DELIVERED";
        if (isAdvanced && workflowEvent.EventType is "DOCUMENT_EXTRACTED" or "QUARANTINE_PROMOTED")
        {
            var regReceipt = new WorkflowEventReceipt(
                workflowEvent.EventId,
                "REGRESSION_PREVENTED",
                DateTimeOffset.UtcNow,
                workflowEvent.CorrelationId);
            pgProcessedEvents[eventKey] = regReceipt;
            return new WorkflowEventOutcome(WorkflowEventProcessingStatus.RegressionPrevented, regReceipt);
        }

        if (workflowEvent.EventType == "PACKAGE_COMPILED")
        {
            const string updateSql = "UPDATE workflow.case_workspace SET state = 'GENERATED' WHERE id = $1 AND tenant_id = $2;";
            await using var updateCmd = new NpgsqlCommand(updateSql, connection);
            updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, workflowEvent.CaseId);
            updateCmd.Parameters.AddWithValue(NpgsqlDbType.Text, tenantId);
            await updateCmd.ExecuteNonQueryAsync(cancellationToken);
        }

        var receipt = new WorkflowEventReceipt(
            workflowEvent.EventId,
            "PROCESSED",
            DateTimeOffset.UtcNow,
            workflowEvent.CorrelationId);
        pgProcessedEvents[eventKey] = receipt;

        return new WorkflowEventOutcome(WorkflowEventProcessingStatus.Processed, receipt);
    }

    // A unit separator cannot appear in a tenant ID (see WorkflowTenant), so no two
    // (tenant, key) pairs collide.
    private static string TenantKey(string tenantId, string key) => $"{tenantId}\u001f{key}";
}
