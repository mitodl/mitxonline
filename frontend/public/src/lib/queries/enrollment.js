import { getCsrfOptions, nextState } from "./util"

export const learnerRecordQueryKey = "learner_record"

export const learnerRecordQuery = (programId: number) => ({
  queryKey:  learnerRecordQueryKey,
  url:       `/api/records/program/${programId}`,
  transform: json => ({
    learnerRecord: json
  }),
  update: {
    learnerRecord: nextState
  }
})

export const sharedLearnerRecordQuery = (uuid: string) => ({
  queryKey:  learnerRecordQueryKey,
  url:       `/api/records/shared/${uuid}`,
  transform: json => ({
    learnerRecord: json
  }),
  update: {
    learnerRecord: nextState
  }
})

export const getLearnerRecordSharingLinkMutation = (
  programId: number,
  partnerSchoolId: number | null
) => ({
  url:  `/api/records/program/${programId}/share/`,
  body: {
    partnerSchool: partnerSchoolId
  },
  options: {
    ...getCsrfOptions(),
    method: "POST"
  },
  transform: json => ({
    learnerRecord: json
  }),
  update: {
    learnerRecord: nextState
  }
})

export const revokeLearnerRecordSharingLinkMutation = (programId: number) => ({
  url:     `/api/records/program/${programId}/revoke/`,
  options: {
    ...getCsrfOptions(),
    method: "POST"
  },
  transform: json => ({
    learnerRecord: json
  }),
  update: {
    learnerRecord: nextState
  }
})
