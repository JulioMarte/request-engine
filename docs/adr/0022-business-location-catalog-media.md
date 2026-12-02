# 0022 — Business, location and catalog media

Status: Proposed (2026-11-05). Owner: Catalog. **Not implemented. No schema,
endpoint or tool is added by this ADR.** It records the options and the decisions
the product owner must take before any media work starts.

## Context

Businesses want to show customers what they offer and where they are: several
photos of the business and of each Location, short videos, and PDF spec sheets
("fichas técnicas") for Offerings. Agents (the business's WhatsApp agent in the
separate `request-engine-agent` repo, MCP clients per ADR 0018) must be able to
find and send that material; staff must manage it from the external app/BFF
(ADR 0020).

Current state, verified in the repository on this branch:

- There is **no media/attachment model and no object storage** in the engine. No
  table, adapter, dependency (no S3 client) or route handles binary content.
- Infrastructure: `compose.yaml` runs only `postgres:18`; `compose.dev.yaml` adds
  the engine image, PostgreSQL 18, OpenBao 2.6.1 and Mailpit. `deploy/` holds
  `authentik/`, `observability/`, `openbao/` and `reference/`. There is **no MinIO
  or other object store** anywhere.
- `organizations.public_profile`, `locations.public_data` and
  `offering_versions.public_data` are `jsonb` returned by `GET /v1/business`
  (`business_get_info`) and the offering reads, but no API sets them (offering
  version edits carry `public_data` forward unchanged). They are not a media store.
- Staff catalog writes are gated by `catalog.manage` (offerings, booking policy,
  location operational profile, configuration edits); agents read
  `GET /v1/business` as service principals holding `business.get_info`, through
  the projected tools `business_get_info`, `catalog_search_offerings` and
  `catalog_get_offering_details`.
- MCP tool results are JSON only (ADR 0018); the gateway stores nothing.
- Repository rule (doc 07): no authoritative lock is held across external network
  I/O. Tenant rows carry `organization_id`, composite tenant FKs and RLS
  (ADR 0008, `INV-TENANT-001`).

The non-media part of "where are you / how do I get there" is handled separately
on this branch: `GET /v1/business` exposes location latitude/longitude and a new
`directions` text column (migration `0008_location_directions`). A map pin needs
no media; this ADR covers only binary assets.

## Decision (proposed direction)

### 1. Model

Catalog owns a tenant table, tentatively `media_assets`, added by **a new appended
forward-only migration** (never by editing an existing revision):

```text
id, organization_id (RLS tenant key)
owner: exactly one of organization / location_id / offering_id
       (typed nullable FKs, composite (organization_id, id) tenant FKs, CHECK exactly-one)
kind              image | video | document
mime_type         from server sniffing, allow-listed
byte_size, sha256 verified at finalize
width, height, duration_ms   where known
original_filename sanitized, display only, never used as a key
caption           bounded text (≤ 1024 chars, WhatsApp-compatible)
alt_text          required for kind = image before it becomes ready-visible
position          explicit integer order per owner
is_primary        at most one per owner (partial unique index)
status            uploading → scanning → ready | rejected → deleted
storage_key       opaque; prefixed by organization id, never trusted for authz
revision          compare-and-set for reorder/edit/delete
created_by / audit provenance
```

Typed nullable FKs are preferred over `(owner_kind, owner_id)` because they give
real referential and tenant-composite integrity. Reordering is a command over the
owner's asset set with `expected_revision`. Staff-facing commands require
`catalog.manage` plus `Idempotency-Key`, following existing Location/Offering
command conventions; reads use `business.get_info` (agents/clients) and
`catalog.read_configuration` (staff, including non-ready assets).

### 2. Storage — options compared

**(A) Engine-owned object storage behind a provider-neutral `ObjectStore` port
(recommended).** One adapter speaking the S3-compatible API: MinIO (or similar)
for self-hosted/dev, any S3-compatible service in cloud. Credentials are platform
secrets resolved through the ADR 0015 secret contract (OpenBao reference backend),
never stored in business tables. PostgreSQL keeps only metadata. Cost: a new
service in compose/reference deployment, backup of a second store, lifecycle
policies, and a new outbound dependency.

**(B) PostgreSQL `bytea` (or large objects) as a bounded stopgap.** Zero new
infrastructure, transactional with metadata, covered by existing backups. Limits:
TOAST rewrites, 1 GB per field, every byte inflates WAL, replication and
`pg_dump`, whole values are materialised in memory on read, and large objects
need separate permission/cleanup handling and bypass RLS-style row thinking.
Acceptable only for small images, low volume and a hard per-tenant quota. The
migration path to (A) is preserved by putting (B) behind the same `ObjectStore`
port and the same HTTP contract (finalize, byte endpoint), so clients do not
change when bytes move.

**(C) Third-party media SaaS (Cloudinary etc.).** Rejected for now: tenant data
leaves the self-hosted boundary, adds a vendor account per install, and couples
the contract to a provider's URL/transform scheme. May return later as another
`ObjectStore`/processing adapter.

Recommendation: (A). (B) only if the owner explicitly wants zero new
infrastructure for a first release, with written size/volume bounds. The storage
backend is an owner decision (decision point 1).

### 3. Upload flow

Never perform object-storage I/O inside an authoritative transaction:

1. `POST …/media` (command, short transaction): validate owner, declared kind,
   declared size/MIME against limits and per-owner quota; insert row `uploading`.
2. Bytes are transferred **outside** any DB lock, either
   (a) client `PUT`s directly to storage with a short-lived presigned URL scoped to
   that one key and content length, or
   (b) the client streams the body through an engine endpoint that writes to the
   store with bounded memory.
3. `POST …/media/{id}/finalize` (separate transaction): read the stored object's
   head/bytes, verify size and sha256, sniff MIME, move to `scanning` (or `ready`
   if scanning is disabled by owner decision), with CAS on `revision`.

A reconciliation sweeper deletes objects without rows and rows stuck in
`uploading`/`scanning` past a deadline. Presigned uploads (a) avoid proxying large
videos through the API; streamed uploads (b) keep storage private to the engine
network and simplify the BFF. Owner decision point 2.

### 4. Read path and exposure

Bytes are never public by default. Two options:

- **Short-lived signed GET URLs** (TTL 5–15 minutes) minted per request after the
  usual tenant/capability check, scoped to one object, never persisted, never
  treated as cacheable truth.
- **Authorized byte endpoint** `GET /v1/media/{id}/content` that re-checks tenant
  and capability and streams the object (or redirects to a signed URL).

Exposure: `GET /v1/business` stays small. Media gets its own operations with tool
projection, tentatively `catalog_media_list` (metadata by owner, `ready` only for
agents) and `catalog_media_get_download_url`; at most a `media_count`/primary-asset
id could be added to business info. Names are tentative.

### 5. MCP and WhatsApp

MCP tool results stay JSON (ADR 0018): tools return metadata plus a signed URL,
never bytes or base64 blobs. The agent fetches bytes over HTTPS itself.

WhatsApp Cloud API constraints to **verify at implementation time**: image 5 MB
(JPEG/PNG), video 16 MB (MP4 H.264/AAC, 3GP), document 100 MB (PDF), captions
about 1024 characters. Engine limits should be at or below these so any ready
asset is sendable. The agent can send either:

- the signed URL as the media `link`: simple, but the URL must be fetchable by
  Meta without authentication for its TTL — anyone holding it in that window can
  read the object; or
- download and upload to the WhatsApp Media API to obtain a media id
  (**preferred** for privacy); the agent may cache media id per asset sha256 for
  WhatsApp's media-id lifetime.

The agent repo only consumes the HTTP contract; it never imports engine code.

### 6. Validation and safety

- MIME by magic bytes on the stored object; client `Content-Type` and extension
  are not trusted. Allow-list: JPEG, PNG, WebP (decision), MP4, 3GP, PDF.
- Size limits enforced at create/presign (declared length, presign condition) and
  verified at finalize.
- Images: strip EXIF (notably GPS) and consider re-encoding to defeat polyglots;
  thumbnails optional (decision point 11).
- Malware scanning (e.g. ClamAV sidecar or provider) with a quarantine state;
  `rejected` assets are never served. PDFs can carry active content (JavaScript,
  embedded files, links); served with `Content-Disposition: attachment` and
  `X-Content-Type-Options: nosniff`.

### 7. Deletion and retention

Soft delete (`deleted`, audit fact) then asynchronous physical purge after a
retention window. Deactivating a Location/Offering hides its media from agent
reads; whether it also schedules purge is an owner decision. Tenant offboarding
purges all objects under the tenant. Audit facts are never hard-deleted.

### 8. Tenancy

`organization_id` on every row with the standard RLS tenant policy and composite
tenant FKs (`INV-TENANT-001`). Object keys are prefixed by organization id for
operational hygiene only; authorization always comes from the row under RLS.
Signed URLs are per object and per request.

## Consequences

- Business, location and offering media become structured, ordered, accessible
  (alt text) catalog data instead of ad hoc URLs in `jsonb`.
- Option A adds a second stateful service to back up, monitor and secure; option B
  shifts that cost into PostgreSQL size, WAL and memory.
- A new outbound provider dependency appears (object store, scanner), with the
  usual fail-closed and reconciliation obligations.
- Agents gain a send-media path without the MCP gateway carrying binaries.
- Guarantees to add at implementation: tenant isolation of media rows and signed
  URLs, no lock across storage I/O, non-ready assets never served.

## Rejected alternatives

- **URLs in `public_profile`/`public_data` jsonb**: no ownership, validation,
  ordering, lifecycle or tenant-checked access.
- **Base64 bytes inside JSON responses or MCP tool results**: memory blow-up,
  breaks the JSON-only gateway contract and caching.
- **Public anonymous buckets**: leaks tenant data and defeats revocation.
- **Trusting object-key prefixes for authorization**: keys are guessable/forgeable.
- **Uploading inside the metadata transaction**: violates the doc 07 lock rule.

## Decision points for the owner

1. Storage backend: (A) object store behind `ObjectStore`, or (B) PostgreSQL
   `bytea` as a bounded stopgap (with which bounds).
2. Upload path: presigned direct PUT + finalize, or streamed through the API.
3. Read path: signed URLs or authorized byte endpoint, and the TTL (5–15 min).
4. WhatsApp sending: is a Meta-fetchable `link` URL acceptable, or require
   download + Media API upload.
5. Malware scanning: provider/sidecar, and whether assets stay unusable until
   scanned.
6. Size and MIME limits per kind (default: WhatsApp limits; WebP yes/no).
7. Maximum assets per owner and per-tenant quota.
8. Retention and purge timing, and whether owner deactivation purges media.
9. Offering media attach to the Offering or to the immutable OfferingVersion.
10. Whether alt text is mandatory for images (proposed: yes).
11. Image processing (thumbnails, re-encoding) in the first scope or later.
12. Who hosts and pays for storage in self-hosted installs (bundled MinIO vs.
    operator-provided S3).
