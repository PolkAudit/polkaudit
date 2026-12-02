'use client'

import { Header } from '@/components/header'
import { DashboardLayout } from '@/components/dashboard-layout'
import { Card } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { EmptyTreasury } from '@/components/empty-treasury'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { Copy, Calendar } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Breadcrumb } from '@/components/breadcrumb'
import { api, type TreasurySpend } from '@/lib/api'
import { toast } from 'sonner'

function formatSpendAmount(spend: TreasurySpend): { primary: string; secondary: string } {
  if (spend.display_status === 'resolved' && spend.amount_display && spend.asset_symbol) {
    return {
      primary: `${spend.amount_display} ${spend.asset_symbol}`,
      secondary: `${spend.value} raw units`,
    }
  }
  return {
    primary: spend.value,
    secondary: 'raw units (asset unresolved)',
  }
}

function spendLifecycleLabel(spend: TreasurySpend): string {
  if (spend.lifecycle_label) return spend.lifecycle_label
  const key = spend.event_key || ''
  if (key.endsWith('Treasury.AssetSpendApproved') || key.endsWith('Treasury.SpendApproved')) {
    return 'Approval'
  }
  if (key.endsWith('Treasury.Awarded') || key.endsWith('Treasury.Paid')) {
    return 'Disbursement'
  }
  return 'Treasury event'
}

export default function TreasuryPage() {
  const [_copied, setCopied] = useState(false)
  const [treasurySpends, setTreasurySpends] = useState<TreasurySpend[]>([])
  const [loading, setLoading] = useState(true)

  const copyToClipboard = (text: string) => {
    navigator.clipboard.writeText(text)
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  useEffect(() => {
    let mounted = true
    ;(async () => {
      try {
        const data = await api.getTreasurySpends()
        if (mounted) setTreasurySpends(data)
      } catch (e) {
        toast.error(e instanceof Error ? e.message : 'Failed to load treasury spends')
      } finally {
        if (mounted) setLoading(false)
      }
    })()
    return () => {
      mounted = false
    }
  }, [])

  const truncateAddr = (addr: string) =>
    addr.length <= 16 ? addr : `${addr.slice(0, 8)}…${addr.slice(-8)}`

  const totalSpends = treasurySpends.length
  const approvals = treasurySpends.filter(
    (s) => (s.event_kind || '').toLowerCase() === 'approval' || spendLifecycleLabel(s) === 'Approval'
  ).length
  const disbursements = treasurySpends.filter(
    (s) =>
      (s.event_kind || '').toLowerCase() === 'disbursement' ||
      spendLifecycleLabel(s) === 'Disbursement'
  ).length
  const lastSpendBlock = treasurySpends.length > 0 ? treasurySpends[0].block_number : 'N/A'

  const statCards = [
    {
      label: 'Indexed events',
      value: totalSpends.toString(),
      subtitle: 'Approvals and disbursements',
    },
    {
      label: 'Approvals',
      value: approvals.toString(),
      subtitle: 'Not payment proof',
    },
    {
      label: 'Disbursements',
      value: disbursements.toString(),
      subtitle: 'Awarded / paid evidence only',
    },
    {
      label: 'Last event block',
      value: lastSpendBlock === 'N/A' ? 'N/A' : `#${Number(lastSpendBlock).toLocaleString()}`,
      subtitle: 'Most recent treasury event',
    },
  ]

  return (
    <DashboardLayout>
      <Header title="Treasury" showSearch={false} />
      <main className="p-8 space-y-6">
        {/* Breadcrumb Navigation */}
        <Breadcrumb items={[{ label: 'Treasury' }]} className="px-2" />

        <div className="px-4 py-3 bg-card border border-border rounded-lg text-sm text-muted-foreground">
          Rows are indexed treasury events. An <span className="text-foreground">approval</span> authorizes
          a spend; it is not proof of payment. Disbursement labels appear only when Awarded/Paid evidence
          is indexed. Coverage is limited to indexed ranges and historical islands — not the full chain.
        </div>

        {/* Stat Cards */}
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {statCards.map((stat, idx) => (
            <Card key={idx} className="bg-card border-border p-6">
              <div className="space-y-2">
                <p className="text-sm text-muted-foreground">{stat.label}</p>
                <div className="flex items-baseline gap-2">
                  <h3 className="text-2xl font-semibold text-foreground">
                    {stat.value}
                  </h3>
                </div>
                <p className="text-xs text-muted-foreground">{stat.subtitle}</p>
              </div>
            </Card>
          ))}
        </div>

        {/* Date Range Filter (Disabled) */}
        <div className="flex items-center gap-2 px-4 py-3 bg-card border border-border rounded-lg">
          <Calendar className="h-4 w-4 text-muted-foreground" />
          <span className="text-sm text-muted-foreground">Date range filter</span>
          <Button variant="ghost" size="sm" className="ml-auto text-xs" disabled>
            Coming soon
          </Button>
        </div>

        {/* Table or Empty State */}
        {loading ? (
          <Card className="bg-card border-border p-8 text-sm text-muted-foreground">Loading treasury…</Card>
        ) : treasurySpends.length === 0 ? (
          <EmptyTreasury />
        ) : (
          <Card className="border border-border rounded-lg shadow-md overflow-hidden">
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow className="bg-muted/40 border-b border-border hover:bg-transparent">
                    <TableHead className="text-xs font-semibold uppercase tracking-wide text-muted-foreground py-3 px-6">
                      ID
                    </TableHead>
                    <TableHead className="text-xs font-semibold uppercase tracking-wide text-muted-foreground py-3 px-6">
                      Status
                    </TableHead>
                    <TableHead className="text-xs font-semibold uppercase tracking-wide text-muted-foreground py-3 px-6">
                      Block
                    </TableHead>
                    <TableHead className="text-xs font-semibold uppercase tracking-wide text-muted-foreground py-3 px-6">
                      Beneficiary
                    </TableHead>
                    <TableHead className="text-xs font-semibold uppercase tracking-wide text-muted-foreground py-3 px-6 text-right">
                      Value
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {treasurySpends.map((spend, idx) => {
                    const amount = formatSpendAmount(spend)
                    return (
                      <TableRow
                        key={spend.id}
                        className={`border-b border-border transition-colors duration-150 cursor-pointer ${
                          idx % 2 === 0 ? 'bg-background' : 'bg-muted/20'
                        } hover:bg-muted/40`}
                      >
                        <TableCell className="text-sm font-mono text-foreground py-3 px-6">
                          {spend.id}
                        </TableCell>
                        <TableCell className="text-sm text-foreground py-3 px-6">
                          {spendLifecycleLabel(spend)}
                        </TableCell>
                        <TableCell className="text-sm font-mono text-foreground py-3 px-6">
                          #{spend.block_number.toLocaleString()}
                        </TableCell>
                        <TableCell className="text-sm py-3 px-6">
                          <div className="flex items-center gap-2">
                            <span className="font-mono text-foreground truncate max-w-xs" title={spend.beneficiary}>
                              {truncateAddr(spend.beneficiary)}
                            </span>
                            <button
                              onClick={() => {
                                copyToClipboard(spend.beneficiary)
                                toast.success('Address copied')
                              }}
                              className="p-1 hover:bg-muted rounded transition-colors duration-150"
                              title="Copy address"
                            >
                              <Copy className="h-4 w-4 text-muted-foreground hover:text-accent" />
                            </button>
                          </div>
                        </TableCell>
                        <TableCell className="text-sm font-mono text-right text-accent py-3 px-6 font-semibold">
                          <div>{amount.primary}</div>
                          <div className="text-[10px] text-muted-foreground font-normal">
                            {amount.secondary}
                          </div>
                        </TableCell>
                      </TableRow>
                    )
                  })}
                </TableBody>
              </Table>
            </div>
          </Card>
        )}
      </main>
    </DashboardLayout>
  )
}
