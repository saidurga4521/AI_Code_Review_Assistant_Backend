from typing import List
from fastapi import APIRouter,HTTPException,status,Depends
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.api.v1.auth import get_current_user, verify_repo_access
from ai_code_review_assistant_backend.db.session import get_db
from ai_code_review_assistant_backend.db.models import DeveloperFeedback,ReviewFinding,PRReview,User
from ai_code_review_assistant_backend.services.feedback_service import record_finding_feedback,get_repository_feedback_stats
from ai_code_review_assistant_backend.schemas.feedback import FeedbackResponse,FeedbackCreateRequest,FeedbackStatsResponse

router=APIRouter(
  tags=['Developer Feedback']
)


def _verify_finding_access(finding_id: int, current_user: User, db: Session) -> ReviewFinding:
  finding = db.query(ReviewFinding).filter(ReviewFinding.id == finding_id).first()
  if not finding:
    raise HTTPException(
      status_code=status.HTTP_404_NOT_FOUND,
      detail=f"ReviewFinding with ID {finding_id} not found.",
    )
  review = db.query(PRReview).filter(PRReview.id == finding.review_id).first()
  if not review:
    raise HTTPException(
      status_code=status.HTTP_404_NOT_FOUND,
      detail=f"PRReview with ID {finding.review_id} not found.",
    )
  verify_repo_access(repo_id=review.repo_id, current_user=current_user, db=db)
  return finding


#1.Submit feedback on a finding
@router.post('/findings/{finding_id}/feedback',response_model=FeedbackResponse,status_code=status.HTTP_201_CREATED)
def submit_finding_feedback(finding_id:int,request:FeedbackCreateRequest,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Submit developer feedback on a specific finding
  """
  _verify_finding_access(finding_id=finding_id, current_user=current_user, db=db)

  try:
    feedback=record_finding_feedback(
      finding_id=finding_id,
      is_useful=request.is_useful,
      db=db,
      reason=request.reason,
      comment=request.comment
    )

    return feedback
  except Exception as e:
    raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )

#2.List all feedback for a specific finding
@router.get('/findings/{finding_id}/feedback',response_model=List[FeedbackResponse])
def get_finding_feedback(finding_id:int,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  List all developer feedback for a specific finding
  """
  finding=_verify_finding_access(finding_id=finding_id, current_user=current_user, db=db)

  feedback_results=db.query(DeveloperFeedback).filter(DeveloperFeedback.finding_id == finding.id).all()
  return feedback_results


#3.Get Feedback stats of repo
@router.get('/repositories/{repo_id}/feedback_stats',response_model=FeedbackStatsResponse)
def get_repo_feedback_stats(repo_id:int,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Get Feedback stats for each repo
  """
  verify_repo_access(repo_id=repo_id, current_user=current_user, db=db)

  try:
    stats=get_repository_feedback_stats(
      repo_id=repo_id,
      db=db
    )
    return stats
  except Exception as e:
     raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )

