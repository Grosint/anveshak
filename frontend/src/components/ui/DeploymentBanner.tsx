import { useQuery } from '@tanstack/react-query'
import { deploymentApi } from '../../api/deployment'
import { deploymentBannerText } from '../../lib/deployment'

/**
 * A persistent strip above every page, the login page included, whenever the
 * deployment is not production. ADR 0010.
 */
export default function DeploymentBanner() {
  const { data, isError } = useQuery({
    queryKey: ['deployment'],
    queryFn: deploymentApi.get,
    // Fixed for the life of the api process.
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  })
  const text = deploymentBannerText(data, isError)
  if (!text) return null

  return (
    <div
      role="status"
      // Above the full-screen overlays (z-50, z-[60]), so no page hides it.
      className="relative z-[70] shrink-0 px-4 py-1.5 text-center text-xs font-medium bg-signal-med text-[#1A0800]"
    >
      {text}
    </div>
  )
}
