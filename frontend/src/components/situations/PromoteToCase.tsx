import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { situationsApi } from '../../api/situations'
import { apiErrorDetail } from '../../lib/apiError'
import { Button } from '../ui/Button'

interface PromoteToCaseProps {
  topicId: string
  situationId: string
  named: boolean
}

/**
 * Promote a Situation to a Case - issue #65.
 *
 * The single analyst write that turns a detected story into a committed
 * investigation. The Case takes the Situation's name as its title and is
 * linked to every signal of it, so an unnamed Situation cannot be promoted:
 * the action says why rather than inventing a title. On success the analyst
 * lands on the new Case.
 */
export function PromoteToCase({ topicId, situationId, named }: PromoteToCaseProps) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const promote = useMutation({
    mutationFn: () => situationsApi.promote(topicId, situationId),
    onSuccess: (created) => {
      void queryClient.invalidateQueries({ queryKey: ['trackers'] })
      navigate(`/cases/${created.id}`)
    },
  })

  return (
    <div className="flex flex-col items-end gap-1 shrink-0">
      <Button
        size="sm"
        onClick={() => promote.mutate()}
        loading={promote.isPending}
        disabled={!named || promote.isPending}
      >
        Promote to Case
      </Button>
      {!named && (
        <p className="text-[10px] text-text-muted text-right max-w-[224px]">
          A Case takes its title from the Situation's name, so this one can be promoted once it is
          named.
        </p>
      )}
      {promote.isError && (
        <p role="alert" className="text-[10px] text-signal-high text-right max-w-[256px]">
          {apiErrorDetail(promote.error, 'Could not open a Case. Try again.')}
        </p>
      )}
    </div>
  )
}
