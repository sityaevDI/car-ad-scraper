import { apiFetch } from './client'

export type ListingStatus = 'active' | 'removed'

export interface ListingOut {
  id: string
  source_id: string
  external_id: string
  canonical_url: string
  title: string
  make: string
  model: string
  production_year: number
  mileage_km: number
  price: number
  currency: string
  fuel_type: string | null
  transmission: string | null
  body_type: string | null
  interior_material: string | null
  air_condition: string | null
  drive_type: string | null
  engine_volume_cc: number | null
  power_hp: number | null
  seats: string | null
  location: string | null
  image_url: string | null
  status: ListingStatus
  first_seen_at: string
  last_seen_at: string
  // Publish date on the source; null until the listing's detail page has been read.
  published_at: string | null
  // published_at ?? first_seen_at, computed by the API (issue #34).
  on_source_since: string
  // Whole days from on_source_since to last_seen_at — time visible on the source, not time to sale.
  days_on_source: number
  last_checked_at: string
  is_following: boolean
  price_score: PriceScoreOut | null
}

export interface ListingSnapshotOut {
  id: string
  captured_at: string
  price: number
  mileage_km: number
  title: string
}

export interface ListingHistoryOut {
  listing: ListingOut
  snapshots: ListingSnapshotOut[]
}

export interface FollowedListingOut {
  listing: ListingOut
  followed_at: string
  price_at_follow: number | null
}

export interface FollowedListingsOut {
  items: FollowedListingOut[]
  total: number
  page: number
  page_size: number
}

export type MarketConfidence = 'insufficient' | 'low' | 'medium' | 'high'

export interface MarketEstimateOut {
  estimated_price: number | null
  currency: string
  price_low: number | null
  price_high: number | null
  confidence: MarketConfidence
  comparable_listings_count: number
  computed_at: string
  algorithm_version: string
}

export interface PriceScoreOut {
  price_ratio: number
  deviation_pct: number
  label: string
}

export interface MarketComparisonOut {
  market: MarketEstimateOut | null
  price_score: PriceScoreOut | null
}

export const listingsApi = {
  listFollowing: (page: number, pageSize: number) =>
    apiFetch<FollowedListingsOut>(`/api/v1/listings/following?page=${page}&page_size=${pageSize}`),
  get: (id: string) => apiFetch<ListingOut>(`/api/v1/listings/${id}`),
  getHistory: (id: string) => apiFetch<ListingHistoryOut>(`/api/v1/listings/${id}/history`),
  follow: (id: string) => apiFetch<void>(`/api/v1/listings/${id}/follow`, { method: 'POST' }),
  unfollow: (id: string) => apiFetch<void>(`/api/v1/listings/${id}/follow`, { method: 'DELETE' }),
  getMarketComparison: (id: string) => apiFetch<MarketComparisonOut>(`/api/v1/listings/${id}/market-comparison`),
}
