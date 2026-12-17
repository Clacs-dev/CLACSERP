"""arquivo digital de documentos + links publicos de validacao (DP 71/23)

Revision ID: d71f23ac1b2e
Revises: c9f2a1b7d4e3
Create Date: 2026-12-17 10:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.models.base import DecimalType


revision: str = 'd71f23ac1b2e'
down_revision: Union[str, Sequence[str], None] = 'c9f2a1b7d4e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'document_archives',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('tenant_id', sa.String(length=36), nullable=False),
        sa.Column('company_id', sa.String(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_by', sa.String(length=36), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_by', sa.String(length=36), nullable=True),
        sa.Column('module', sa.String(length=12), nullable=False),
        sa.Column('kind', sa.String(length=12), nullable=False),
        sa.Column('source_id', sa.String(length=36), nullable=False),
        sa.Column('doc_type', sa.String(length=10), nullable=False),
        sa.Column('doc_number', sa.String(length=50), nullable=False),
        sa.Column('party_id', sa.String(length=36), nullable=True),
        sa.Column('party_name', sa.String(length=200), nullable=True),
        sa.Column('party_nif', sa.String(length=30), nullable=True),
        sa.Column('issue_date', sa.Date(), nullable=False),
        sa.Column('year', sa.Integer(), nullable=False),
        sa.Column('month', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('total', DecimalType(18, 2), nullable=False),
        sa.Column('filename', sa.String(length=120), nullable=False),
        sa.Column('content_type', sa.String(length=60), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('fiscal_hash', sa.String(length=172), nullable=True),
        sa.Column('storage_backend', sa.String(length=12), nullable=False),
        sa.Column('storage_key', sa.String(length=300), nullable=False),
        sa.Column('content', sa.LargeBinary(), nullable=True),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id'], name=op.f('fk_document_archives_company_id_companies')),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_document_archives_tenant_id_tenants')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_document_archives')),
        sa.UniqueConstraint('company_id', 'kind', 'source_id', name='uq_document_archives_source'),
    )
    op.create_index(op.f('ix_document_archives_company_id'), 'document_archives', ['company_id'])
    op.create_index(op.f('ix_document_archives_tenant_id'), 'document_archives', ['tenant_id'])
    op.create_index(op.f('ix_document_archives_module'), 'document_archives', ['module'])
    op.create_index(op.f('ix_document_archives_kind'), 'document_archives', ['kind'])
    op.create_index(op.f('ix_document_archives_source_id'), 'document_archives', ['source_id'])
    op.create_index(op.f('ix_document_archives_doc_number'), 'document_archives', ['doc_number'])
    op.create_index(op.f('ix_document_archives_issue_date'), 'document_archives', ['issue_date'])
    op.create_index(op.f('ix_document_archives_year'), 'document_archives', ['year'])
    op.create_index(op.f('ix_document_archives_month'), 'document_archives', ['month'])

    op.create_table(
        'document_shares',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('tenant_id', sa.String(length=36), nullable=False),
        sa.Column('company_id', sa.String(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_by', sa.String(length=36), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_by', sa.String(length=36), nullable=True),
        sa.Column('archive_id', sa.String(length=36), nullable=False),
        sa.Column('token', sa.String(length=64), nullable=False),
        sa.Column('visibility', sa.String(length=12), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('note', sa.String(length=300), nullable=True),
        sa.Column('view_count', sa.Integer(), nullable=False),
        sa.Column('last_viewed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['archive_id'], ['document_archives.id'], ondelete='CASCADE', name=op.f('fk_document_shares_archive_id_document_archives')),
        sa.ForeignKeyConstraint(['company_id'], ['companies.id'], name=op.f('fk_document_shares_company_id_companies')),
        sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], name=op.f('fk_document_shares_tenant_id_tenants')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_document_shares')),
    )
    op.create_index(op.f('ix_document_shares_company_id'), 'document_shares', ['company_id'])
    op.create_index(op.f('ix_document_shares_tenant_id'), 'document_shares', ['tenant_id'])
    op.create_index(op.f('ix_document_shares_archive_id'), 'document_shares', ['archive_id'])
    op.create_index(op.f('ix_document_shares_token'), 'document_shares', ['token'], unique=True)

    op.create_table(
        'document_share_recipients',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('share_id', sa.String(length=36), nullable=False),
        sa.Column('email', sa.String(length=200), nullable=False),
        sa.Column('token', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('view_count', sa.Integer(), nullable=False),
        sa.Column('last_viewed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['share_id'], ['document_shares.id'], ondelete='CASCADE', name=op.f('fk_document_share_recipients_share_id_document_shares')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_document_share_recipients')),
        sa.UniqueConstraint('share_id', 'email', name='uq_share_recipients_email'),
    )
    op.create_index(op.f('ix_document_share_recipients_share_id'), 'document_share_recipients', ['share_id'])
    op.create_index(op.f('ix_document_share_recipients_token'), 'document_share_recipients', ['token'], unique=True)


def downgrade() -> None:
    op.drop_table('document_share_recipients')
    op.drop_table('document_shares')
    op.drop_table('document_archives')
