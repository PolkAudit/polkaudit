import { api, TreasurySpend } from '@/lib/api';
import { Topbar } from '@/components/topbar';

function lifecycleLabel(spend: TreasurySpend): string {
  if (spend.lifecycle_label) return spend.lifecycle_label;
  const key = spend.event_key || '';
  if (key.endsWith('Treasury.AssetSpendApproved') || key.endsWith('Treasury.SpendApproved')) {
    return 'Approval';
  }
  if (key.endsWith('Treasury.Awarded') || key.endsWith('Treasury.Paid')) {
    return 'Disbursement';
  }
  return 'Treasury event';
}

function formatAmount(spend: TreasurySpend): string {
  if (spend.display_status === 'resolved' && spend.amount_display && spend.asset_symbol) {
    return `${spend.amount_display} ${spend.asset_symbol}`;
  }
  return `${spend.value} raw`;
}

export default async function TreasuryPage() {
    const spends = await api.getTreasurySpends();

    return (
        <div className="flex flex-col">
            <Topbar title="Treasury events" showSearch={true} />
            <div className="flex-1 space-y-6 p-4 lg:p-6">
                <p className="text-sm text-muted-foreground">
                    Approvals authorize spends; disbursements require Awarded/Paid evidence. Indexed
                    coverage only — not full-chain history.
                </p>
                <div className="rounded-md border">
                    <table className="w-full text-sm text-left">
                        <thead className="bg-muted/50 text-muted-foreground font-medium">
                            <tr>
                                <th className="p-4">Status</th>
                                <th className="p-4">Block</th>
                                <th className="p-4">Beneficiary</th>
                                <th className="p-4 text-right">Value</th>
                            </tr>
                        </thead>
                        <tbody>
                            {spends.map((s: TreasurySpend) => (
                                <tr key={s.id} className="border-t hover:bg-muted/50">
                                    <td className="p-4">{lifecycleLabel(s)}</td>
                                    <td className="p-4">{s.block_number}</td>
                                    <td className="p-4 font-mono text-xs">{s.beneficiary}</td>
                                    <td className="p-4 text-right font-medium">{formatAmount(s)}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    );
}
